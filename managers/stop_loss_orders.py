"""손절 매니저 — 매도 주문 실행·취소·장마감/수동 청산."""
import logging
import asyncio
import time
from typing import Dict, List, Optional, Tuple
from sqlalchemy.orm import Session
from api.kiwoom_api import KiwoomAPI, _parse_kiwoom_int
from core.models import Position, SellOrder, get_db
from core.config import Config
from utils.auto_trade_activity_log import log_activity
from utils.market_hours import is_krx_session, is_krx_trading_day
from utils.datetime_kst import as_kst, kst_today, utc_now_naive
from managers.stop_loss_helpers import (
    _holding_rows_for_code,
    _sell_reason_display,
    _sell_reason_rank,
    effective_sellable_qty,
    is_sell_qty_shortage_error,
)

logger = logging.getLogger(__name__)


class SellOrderMixin:
    """매도 주문 생성·우선순위 정리·청산 실행 (StopLossManager 믹스인)."""

    async def _run_market_close_liquidation(self):
        """장마감 슬롯 정리 — 당일 종가배팅은 유지, 익일 플러스·이틀 초과 종가배팅은 청산."""
        s = self.auto_trade_settings
        liq_time = getattr(s, "liquidate_time", "15:10") if s else "15:10"
        try:
            holdings_map, _ = await self._fetch_balance_holdings()
            if not holdings_map:
                logger.debug("🛡️ [STOP_LOSS] 장마감 청산 — 보유 종목 없음")
                return

            from utils.overnight_keep import (
                OvernightCandidate,
                is_today_jongga,
                jongga_close_force_reason,
                jongga_force_liquidate_at_close,
                select_overnight_keep,
            )

            today = kst_today()
            keep_slots = 3
            per_strat = 1
            try:
                keep_slots = int(getattr(s, "overnight_keep_slots", None) or 3)
            except (TypeError, ValueError):
                keep_slots = 3
            try:
                per_strat = int(getattr(s, "overnight_max_per_strategy", None) or 1)
            except (TypeError, ValueError):
                per_strat = 1
            fractal_force = bool(getattr(s, "fractal_liquidate_before_close", True)) if s else True

            targets: List[Tuple[int, dict]] = []
            candidates: List[OvernightCandidate] = []
            for db in get_db():
                session: Session = db
                for code, holding in holdings_map.items():
                    qty = _parse_kiwoom_int(holding.get("qty"))
                    if qty <= 0:
                        continue
                    pos = None
                    for p in _holding_rows_for_code(session, code):
                        pos = p
                        break
                    if not pos:
                        logger.warning(
                            f"🛡️ [STOP_LOSS] 장마감 청산 — DB HOLDING 포지션 없음 ({code}), "
                            f"키움 {holding.get('stk_nm', code)} {qty}주"
                        )
                        continue
                    from utils.eval_pnl import apply_holding_to_position
                    apply_holding_to_position(pos, holding)
                    pid = int(pos.id)
                    sk = getattr(pos, "strategy_key", None)
                    buy_t = getattr(pos, "buy_time", None)
                    rate = float(getattr(pos, "current_profit_loss_rate", None) or 0)
                    sk_norm = (sk or "").strip().lower()
                    frac_force = fractal_force and sk_norm == "fractal"
                    jg_force = jongga_force_liquidate_at_close(sk, buy_t, today, rate)
                    force_reason = ""
                    if jg_force:
                        force_reason = jongga_close_force_reason(buy_t, today, rate)
                    elif frac_force:
                        force_reason = "프랙탈 당일청산"
                    candidates.append(
                        OvernightCandidate(
                            position_id=pid,
                            strategy_key=sk or "legacy",
                            pnl_rate=rate,
                            is_today_jongga=is_today_jongga(sk, buy_t, today),
                            force_liquidate=frac_force or jg_force,
                            force_reason=force_reason,
                            stock_code=str(pos.stock_code or code),
                            stock_name=str(pos.stock_name or holding.get("stk_nm") or code),
                        )
                    )
                    targets.append((pid, holding))
                session.commit()
                break

            if not targets:
                return

            keep_ids, kept_rows, liq_rows = select_overnight_keep(
                candidates, keep_slots=keep_slots, max_per_strategy=per_strat,
            )
            liquidate_ids = {r.position_id for r in liq_rows}
            force_reason_by_id = {
                r.position_id: (r.force_reason or "")
                for r in liq_rows
                if r.force_reason
            }

            logger.warning(
                f"🛡️ [STOP_LOSS] 장마감 청산 시작 ({liq_time}) — "
                f"보유 {len(targets)}종목 · 오버나잇 유지 {len(keep_ids)} "
                f"(당일종가배팅 제외 슬롯 {keep_slots}) · 정리 {len(liquidate_ids)}"
            )
            for row in kept_rows:
                tag = "당일종가배팅" if row.is_today_jongga else row.strategy_key
                log_activity(
                    "SELL",
                    f"장마감 오버나잇 유지 — {row.stock_name} ({tag} {row.pnl_rate:+.2f}%)",
                    "info",
                    stock_code=row.stock_code,
                    reason="MARKET_CLOSE",
                )
            log_activity(
                "SELL",
                f"장마감 슬롯 정리 시작 — {len(liquidate_ids)}종목 ({liq_time})",
                "warn",
            )

            sell_targets = [(pid, h) for pid, h in targets if pid in liquidate_ids]
            for idx, (position_id, holding) in enumerate(sell_targets, 1):
                position = None
                stock_label = str(holding.get("stk_nm") or position_id)
                try:
                    for db in get_db():
                        position = db.query(Position).filter(Position.id == position_id).first()
                        break
                    if not position:
                        log_activity(
                            "SELL",
                            f"장마감 청산 생략 — 포지션 #{position_id} DB 없음",
                            "warn",
                        )
                        continue
                    stock_label = position.stock_name

                    # 이미 접수된 매도가 있으면 키움 미체결이 수량을 잠근다.
                    # DB만 취소하고 재주문하면 800033이 난다.
                    if await self._has_any_pending_sell_order(position.id):
                        msg = f"장마감 청산 대기 — {position.stock_name} (매도 주문 진행 중)"
                        logger.info(f"🛡️ [STOP_LOSS] {msg}")
                        log_activity("SELL", msg, "info", stock_code=position.stock_code, reason="MARKET_CLOSE")
                        continue

                    cur = _parse_kiwoom_int(holding.get("cur_pr")) or position.current_price
                    if not cur:
                        cur = await self._get_current_price(position.stock_code)
                    if not cur:
                        msg = f"장마감 청산 생략 — {position.stock_name}: 현재가 없음"
                        logger.warning(f"🛡️ [STOP_LOSS] {msg}")
                        log_activity("SELL", msg, "warn", stock_code=position.stock_code, reason="MARKET_CLOSE")
                        continue

                    pl, rate = self._calc_profit(position, int(cur), holding)
                    close_tag = force_reason_by_id.get(position_id) or f"장마감 슬롯 정리 ({liq_time})"
                    detail = (
                        f"{close_tag} | "
                        f"{position.buy_quantity}주 | 손익 {rate:+.2f}%"
                    )
                    logger.warning(
                        f"🛡️ [STOP_LOSS] 장마감 청산 — {position.stock_name}: {rate:+.2f}%"
                    )
                    await self._execute_sell_order(position, int(cur), "MARKET_CLOSE", detail)
                    if idx < len(sell_targets):
                        await asyncio.sleep(2)
                except Exception as e:
                    logger.error(f"🛡️ [STOP_LOSS] 장마감 청산 오류 — {stock_label}: {e}")
                    log_activity(
                        "SELL",
                        f"장마감 청산 오류 — {stock_label}: {e}",
                        "warn",
                        reason="MARKET_CLOSE",
                    )
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 장마감 전량청산 중 오류: {e}")

    def _is_in_liquidation_window(self) -> bool:
        """장 마감 전 전량청산 유효 구간 — 평일, liquidate_time(기본 15:10) ~ 15:20."""
        s = self.auto_trade_settings
        kst = as_kst()
        if not is_krx_trading_day(kst):
            return False
        t = getattr(s, "liquidate_time", "") or "15:10" if s else "15:10"
        try:
            lh, lm = map(int, str(t).split(":"))
            start = (lh, lm)
            end = (15, 20)
            now_t = (kst.hour, kst.minute)
            in_time = start <= now_t <= end
        except Exception:
            return False
        if not s or not getattr(s, "liquidate_before_close", False):
            if in_time:
                logger.warning(
                    "🛡️ [STOP_LOSS] 장마감 청산 시각(%s)이나 liquidate_before_close=OFF — 청산 미실행",
                    t,
                )
            return False
        return in_time

    def _is_past_liquidation_time(self) -> bool:
        """청산 트리거 시각 경과 (장마감 윈도우 안에서만 True)."""
        return self._is_in_liquidation_window()

    async def _broker_cancel_sell(self, sell: SellOrder) -> bool:
        """키움 원주문 취소. 성공 시에만 True."""
        oid = str(sell.sell_order_id or "").strip()
        if not oid:
            return False
        try:
            result = await self.kiwoom_api.cancel_order(
                stock_code=sell.stock_code,
                order_no=oid,
                quantity=int(sell.sell_quantity or 0),
            )
            return bool(result.get("success"))
        except Exception as e:
            logger.warning(f"🛡️ [STOP_LOSS] 키움 주문취소 실패 — {sell.stock_name} #{sell.id}: {e}")
            return False

    async def _has_pending_sell_order(self, position_id: int, for_reason: Optional[str] = None) -> bool:
        """미체결/체결대기 매도 주문 존재 여부. for_reason보다 높은 우선순위 주문만 차단."""
        block_rank = _sell_reason_rank(for_reason) if for_reason else 9
        for db in get_db():
            session: Session = db
            rows = session.query(SellOrder).filter(
                SellOrder.position_id == position_id,
                SellOrder.status.in_(("PENDING", "ORDERED")),
            ).all()
            for row in rows:
                if _sell_reason_rank(row.sell_reason) <= block_rank:
                    return True
            return False
        return False

    async def _has_any_pending_sell_order(self, position_id: int) -> bool:
        """PENDING/ORDERED 매도 주문이 하나라도 존재하는지(우선순위 무관)."""
        for db in get_db():
            session: Session = db
            row = session.query(SellOrder).filter(
                SellOrder.position_id == position_id,
                SellOrder.status.in_(("PENDING", "ORDERED")),
            ).first()
            return row is not None
        return False

    async def _cancel_inferior_sell_orders(self, session: Session, position_id: int, new_reason: str) -> int:
        """새 청산 사유가 더 긴급하면 기존 하위 주문 취소. 키움 취소 성공 후에만 DB CANCELLED."""
        new_rank = _sell_reason_rank(new_reason)
        n = 0
        for sell in session.query(SellOrder).filter(
            SellOrder.position_id == position_id,
            SellOrder.status.in_(("PENDING", "ORDERED")),
        ).all():
            if _sell_reason_rank(sell.sell_reason) > new_rank:
                if sell.status == "PENDING" and not str(sell.sell_order_id or "").strip():
                    sell.status = "CANCELLED"
                    n += 1
                    logger.info(
                        f"🛡️ [STOP_LOSS] 하위 매도 취소 — {sell.stock_name} "
                        f"{sell.sell_reason} → {new_reason}"
                    )
                    continue
                ok = await self._broker_cancel_sell(sell)
                if ok:
                    sell.status = "CANCELLED"
                    n += 1
                    logger.info(
                        f"🛡️ [STOP_LOSS] 하위 매도 키움취소 — {sell.stock_name} "
                        f"{sell.sell_reason} → {new_reason}"
                    )
                else:
                    logger.warning(
                        f"🛡️ [STOP_LOSS] 하위 매도 키움취소 실패 — {sell.stock_name} "
                        f"#{sell.id} ORDERED 유지 (재주문 금지)"
                    )
        return n

    async def _cancel_all_open_sell_orders(self, session: Session, position_id: int) -> int:
        """포지션의 미완료 매도: 키움 취소 성공 또는 미접수 PENDING만 DB 취소."""
        n = 0
        for sell in session.query(SellOrder).filter(
            SellOrder.position_id == position_id,
            SellOrder.status.in_(("PENDING", "ORDERED")),
        ).all():
            if sell.status == "PENDING" and not str(sell.sell_order_id or "").strip():
                sell.status = "CANCELLED"
                n += 1
                logger.info(
                    f"🛡️ [STOP_LOSS] 매도 취소(수동청산) — {sell.stock_name} "
                    f"#{sell.id} ({sell.sell_reason})"
                )
                continue
            ok = await self._broker_cancel_sell(sell)
            if ok:
                sell.status = "CANCELLED"
                n += 1
                logger.info(
                    f"🛡️ [STOP_LOSS] 매도 키움취소(수동청산) — {sell.stock_name} "
                    f"#{sell.id} ({sell.sell_reason})"
                )
            else:
                logger.warning(
                    f"🛡️ [STOP_LOSS] 매도 키움취소 실패 — {sell.stock_name} "
                    f"#{sell.id} 유지"
                )
        return n

    async def execute_manual_liquidation(self, position_id: int) -> Dict:
        """대시보드 수동 청산 — 기존 매도 주문 정리 후 전량 시장가 매도."""
        position = None
        cancelled = 0
        for db in get_db():
            session: Session = db
            position = session.query(Position).filter(Position.id == position_id).first()
            if not position:
                return {"success": False, "error": "포지션을 찾을 수 없습니다."}
            if position.status != "HOLDING":
                return {"success": False, "error": "매도 가능한 포지션이 아닙니다."}
            cancelled = await self._cancel_all_open_sell_orders(session, position_id)
            # commit(expire_on_commit) 후 세션 종료 시 DetachedInstanceError 방지
            _ = (
                position.id,
                position.stock_code,
                position.stock_name,
                position.buy_quantity,
                position.buy_price,
                position.current_price,
            )
            session.expunge(position)
            session.commit()
            break

        sell_price = await self._get_current_price(position.stock_code) or position.current_price
        if not sell_price:
            return {"success": False, "error": "현재가 조회 실패"}

        await self._execute_sell_order(
            position,
            int(sell_price),
            "MANUAL",
            "대시보드 수동 청산",
        )

        latest = None
        for db in get_db():
            session: Session = db
            latest = (
                session.query(SellOrder)
                .filter(SellOrder.position_id == position_id)
                .order_by(SellOrder.created_at.desc())
                .first()
            )
            break

        if latest and latest.sell_reason == "MANUAL":
            if latest.status in ("PENDING", "ORDERED"):
                log_activity(
                    "SELL",
                    f"수동 청산 주문 — {position.stock_name} {position.buy_quantity}주 @ 시장가",
                    "warn",
                    stock_code=position.stock_code,
                    reason="MANUAL",
                )
                await self.reconcile_after_manual_sell()
                return {
                    "success": True,
                    "message": f"{position.stock_name} 시장가 청산 주문을 접수했습니다.",
                    "position_id": position_id,
                    "sell_price": int(sell_price),
                    "cancelled_orders": cancelled,
                }
            if latest.status == "FAILED":
                return {"success": False, "error": "매도 주문이 거부되었습니다. 키움 계좌·장 시간을 확인하세요."}

        if await self._has_pending_sell_order(position_id, for_reason="MANUAL"):
            return {"success": False, "error": "매도 주문이 이미 진행 중입니다."}

        return {"success": False, "error": "매도 주문을 접수하지 못했습니다."}

    async def _prepare_sell(self, position_id: int, sell_reason: str) -> None:
        """매도 전 hygiene + 하위 주문 취소."""
        for db in get_db():
            session: Session = db
            account_number = (
                Config.KIWOOM_MOCK_ACCOUNT_NUMBER
                if Config.KIWOOM_USE_MOCK_ACCOUNT
                else Config.KIWOOM_ACCOUNT_NUMBER
            )
            balance = await self.kiwoom_api.get_account_balance(account_number)
            holdings = self._holdings_qty_map(balance)
            self._reconcile_sell_order_hygiene(session, holdings)
            await self._cancel_inferior_sell_orders(session, position_id, sell_reason)
            session.commit()
            break

    async def _execute_sell_order(
        self,
        position: Position,
        sell_price: int,
        sell_reason: str,
        sell_reason_detail: str,
        quantity: Optional[int] = None,
    ):
        """매도 주문 실행 (체결 확정은 _reconcile_sell_orders_and_holdings에서 처리)."""
        try:
            cooldown_until = self._sell_qty_shortage_cooldown.get(position.id, 0.0)
            now_mono = time.monotonic()
            if cooldown_until > now_mono:
                logger.info(
                    f"🛡️ [STOP_LOSS] 매도 주문 생략 — {position.stock_name}: "
                    f"매도가능수량 부족 재확인 대기 ({cooldown_until - now_mono:.0f}초)"
                )
                return
            self._sell_qty_shortage_cooldown.pop(position.id, None)

            if await self._has_any_pending_sell_order(position.id):
                logger.info(
                    f"🛡️ [STOP_LOSS] 매도 주문 생략 — {position.stock_name}: "
                    f"미체결/대기 매도 있음"
                )
                log_activity(
                    "SELL",
                    f"매도 생략 — {position.stock_name} ({_sell_reason_display(sell_reason, detail=sell_reason_detail)}): 동일/상위 주문 대기 중",
                    "info",
                    stock_code=position.stock_code,
                    reason=sell_reason,
                )
                return

            qty = int(quantity) if quantity and int(quantity) > 0 else int(position.buy_quantity or 0)
            if qty <= 0:
                logger.warning(f"🛡️ [STOP_LOSS] 매도 수량 0 — {position.stock_name}")
                return
            if qty > int(position.buy_quantity or 0):
                qty = int(position.buy_quantity or 0)

            # 매도 직전에는 캐시를 쓰지 않는다. 부분체결 직후의 15초 캐시가
            # 예전 보유수량으로 과다 주문을 만드는 것을 방지한다.
            account_number = (
                Config.KIWOOM_MOCK_ACCOUNT_NUMBER
                if Config.KIWOOM_USE_MOCK_ACCOUNT
                else Config.KIWOOM_ACCOUNT_NUMBER
            )
            balance = await self.kiwoom_api.get_account_balance(
                account_number, force_refresh=True,
            )
            acct_qty = None
            sellable_field = None
            if balance and not balance.get("_error") and not balance.get("_stale"):
                qty_map = self._holdings_qty_map(balance)
                sell_map = self._holdings_sellable_map(balance)
                code = KiwoomAPI.normalize_stock_code(position.stock_code or "")
                acct_qty = int(qty_map.get(code, 0) or 0)
                sellable_field = sell_map.get(code)

            unfilled_items, unfilled_ok = await self._fetch_unfilled_sells(force=True)
            locked = self._open_sell_locked_qty(position.stock_code, unfilled_items) if unfilled_ok else 0
            if unfilled_ok and locked > 0:
                logger.info(
                    f"🛡️ [STOP_LOSS] 매도 주문 생략 — {position.stock_name}: "
                    f"키움 미체결 매도 {locked}주"
                )
                log_activity(
                    "SELL",
                    f"매도 생략 — {position.stock_name}: 미체결 매도 {locked}주 (잠금)",
                    "warn",
                    stock_code=position.stock_code,
                    reason=sell_reason,
                )
                return

            if acct_qty is not None:
                if acct_qty <= 0:
                    logger.warning(
                        f"🛡️ [STOP_LOSS] 계좌 잔량 0 — 매도 생략 {position.stock_name} "
                        f"(DB {position.buy_quantity}주)"
                    )
                    log_activity(
                        "SELL",
                        f"매도 생략 — {position.stock_name}: 계좌 잔량 0 (이미 청산)",
                        "warn",
                        stock_code=position.stock_code,
                        reason=sell_reason,
                    )
                    return
                sellable = effective_sellable_qty(
                    acct_qty,
                    sellable_field if unfilled_ok or sellable_field is not None else None,
                    locked,
                )
                if sellable <= 0:
                    logger.info(
                        f"🛡️ [STOP_LOSS] 매도 주문 생략 — {position.stock_name}: "
                        f"매도가능 0 (보유 {acct_qty}주, 잠금 {locked}주)"
                    )
                    log_activity(
                        "SELL",
                        f"매도 생략 — {position.stock_name}: 매도가능수량 0 (미체결 잠금)",
                        "warn",
                        stock_code=position.stock_code,
                        reason=sell_reason,
                    )
                    return
                if qty > sellable:
                    logger.info(
                        f"🛡️ [STOP_LOSS] 매도수량 조정 {qty}→{sellable}주 "
                        f"— {position.stock_name} (매도가능)"
                    )
                    qty = sellable
                if int(position.buy_quantity or 0) != acct_qty:
                    position.buy_quantity = acct_qty

            logger.info(f"🛡️ [STOP_LOSS] 매도 주문 실행 - {position.stock_name}: {sell_reason} {qty}주")
            
            # 매도 주문 생성
            sell_order_id = await self._create_sell_order(
                position, sell_price, sell_reason, sell_reason_detail, quantity=qty,
            )
            if not sell_order_id:
                return
            
            # KRX 정규장: 시장가. NXT 연장(08:00전·15:30후): NXT는 시장가 미지원 → SOR+지정가
            if is_krx_session():
                stex_tp = "KRX"
                order_price = 0
                order_type = "3"
                order_label = "시장가"
            else:
                stex_tp = "SOR"
                order_price = int(sell_price or 0)
                order_type = "0"
                order_label = f"SOR지정가@{order_price:,}"
                if order_price <= 0:
                    logger.warning(
                        f"🛡️ [STOP_LOSS] NXT/연장 매도 단가 없음 — 생략 {position.stock_name}"
                    )
                    await self._update_sell_order_status(sell_order_id, "FAILED", "")
                    return

            # 키움 API로 매도 주문
            result = await self.kiwoom_api.place_sell_order(
                stock_code=position.stock_code,
                quantity=qty,
                price=order_price,
                order_type=order_type,
                dmst_stex_tp=stex_tp,
            )
            
            if result.get("success"):
                msg = (
                    f"매도 주문 {_sell_reason_display(sell_reason, detail=sell_reason_detail)} — "
                    f"{position.stock_name} {qty}주 "
                    f"@ {sell_price:,}원 ({order_label})"
                )
                logger.info(f"🛡️ [STOP_LOSS] 매도 주문 성공 - {position.stock_name}: {qty}주 ({order_label})")
                log_activity("SELL", msg, "info", stock_code=position.stock_code, reason=sell_reason)
                
                # 매도 주문 접수 — 포지션 청산은 계좌 체결 확인 후 reconcile에서 처리
                await self._update_sell_order_status(sell_order_id, "ORDERED", result.get("order_id", ""))
                if sell_reason == "STOP_LOSS" and getattr(position, "strategy_key", None) == "ymgp":
                    try:
                        from utils.ymgp_engine import mark_stopped
                        mark_stopped(position.stock_code, self.auto_trade_settings)
                    except Exception:
                        pass
                
            else:
                error_msg = result.get("error", "알 수 없는 오류")
                # 이미 체결된 뒤 중복 매도 → 800033. FAILED로 두면 매 사이클 재시도 스팸.
                if is_sell_qty_shortage_error(error_msg):
                    recovered = await self._recover_sell_after_qty_shortage(
                        position, sell_order_id, sell_reason, error_msg,
                        requested_qty=qty, sell_price=sell_price,
                    )
                    if recovered:
                        return
                logger.error(f"🛡️ [STOP_LOSS] 매도 주문 실패 - {position.stock_name}: {error_msg}")
                log_activity("SELL", f"매도 실패 {position.stock_name}: {error_msg}", "warn", stock_code=position.stock_code, reason=sell_reason)
                await self._update_sell_order_status(sell_order_id, "FAILED", error_msg)
                
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 매도 주문 실행 오류 - {position.stock_name}: {e}")

    async def _create_sell_order(
        self,
        position: Position,
        sell_price: int,
        sell_reason: str,
        sell_reason_detail: str,
        quantity: Optional[int] = None,
    ) -> Optional[int]:
        """매도 주문 생성 — DB id 반환 (세션 분리 안전)."""
        try:
            qty = int(quantity) if quantity and int(quantity) > 0 else int(position.buy_quantity or 0)
            if not sell_price:
                from utils.position_sell_backfill import _infer_sell_price
                sell_price = _infer_sell_price(position)
            sell_order_id = None
            for db in get_db():
                session: Session = db
                sell_order = SellOrder(
                    position_id=position.id,
                    stock_code=position.stock_code,
                    stock_name=position.stock_name,
                    sell_price=sell_price,
                    sell_quantity=qty,
                    sell_amount=sell_price * qty,
                    sell_reason=sell_reason,
                    sell_reason_detail=sell_reason_detail,
                    profit_loss=(sell_price - position.buy_price) * qty if position.buy_price else 0,
                    profit_loss_rate=(sell_price - position.buy_price) / position.buy_price * 100 if position.buy_price else 0,
                    status="PENDING"
                )
                session.add(sell_order)
                session.commit()
                sell_order_id = sell_order.id
                break
            
            return sell_order_id
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 매도 주문 생성 오류: {e}")
            raise
    
    async def _update_sell_order_status(self, sell_order_id: int, status: str, order_id_or_error: str = ""):
        """매도 주문 상태 업데이트. FAILED 시 order_id_or_error → sell_reason_detail 저장."""
        try:
            for db in get_db():
                session: Session = db
                sell_order = session.query(SellOrder).filter(SellOrder.id == sell_order_id).first()
                if sell_order:
                    sell_order.status = status
                    if status == "FAILED":
                        if order_id_or_error:
                            sell_order.sell_reason_detail = str(order_id_or_error)[:200]
                    elif status == "ORDERED" and order_id_or_error:
                        sell_order.sell_order_id = order_id_or_error
                        sell_order.ordered_at = utc_now_naive()
                    elif status == "COMPLETED":
                        sell_order.completed_at = utc_now_naive()
                    session.commit()
                break
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 매도 주문 상태 업데이트 오류: {e}")
