"""손절 매니저 — 키움 잔고 ↔ DB 포지션 동기화와 매도 체결 확정."""
import logging
import asyncio
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from sqlalchemy.orm import Session
from api.kiwoom_api import KiwoomAPI, _parse_kiwoom_int
from core.models import Position, PositionBuyFill, SellOrder, get_db
from core.config import Config
from utils.auto_trade_activity_log import log_activity
from utils.market_hours import is_krx_session, is_stop_loss_monitoring_session
from utils.datetime_kst import now_kst, utc_now_naive
from utils.sell_reason_labels import coarse_position_status
from notifications.trade_alert import notify_sell_filled_async, sell_fill_snapshot
from managers.stop_loss_helpers import (
    STALE_SELL_ORDER_MINUTES,
    _buy_age_seconds,
    _collapse_duplicate_holdings,
    _holding_rows_for_code,
    _required_missing_confirms,
    _sell_price_tag,
    _sell_reason_display,
    _within_buy_settle_grace,
    is_unfilled_sell_side,
    remaining_position_quantity,
)

logger = logging.getLogger(__name__)


class ReconcileMixin:
    """계좌 잔고(kt00004)·미체결 기준 포지션/매도주문 정합 (StopLossManager 믹스인)."""
    
    async def _fetch_balance_holdings(self) -> Tuple[Dict[str, dict], Optional[dict]]:
        """키움 계좌 잔고 → (종목별 보유 dict, raw balance)."""
        from utils.eval_pnl import holdings_by_code

        account_number = (
            Config.KIWOOM_MOCK_ACCOUNT_NUMBER
            if Config.KIWOOM_USE_MOCK_ACCOUNT
            else Config.KIWOOM_ACCOUNT_NUMBER
        )
        balance = await self.kiwoom_api.get_account_balance(account_number)
        return holdings_by_code(balance), balance

    async def sync_holdings_from_api(self, force: bool = False):
        """키움 잔고 ↔ DB 포지션 동기화 (체결 확인 + API 평가손익).

        force는 하위 호환용 — 잔고(kt00004) 동기화는 장외에도 수행.
        NXT 연장(손절 모니터 세션·KRX 외)에는 종목별 통합/NXT 시세로 현재가를 보정.
        동시 호출은 락으로 직렬화(대시보드 live 갱신 + 모니터 중첩 방지).
        """
        if self._holdings_sync_lock.locked() and not force:
            logger.debug("🛡️ [STOP_LOSS] 포지션 동기화 진행 중 — 스킵")
            return
        async with self._holdings_sync_lock:
            await self._reconcile_sell_orders_and_holdings()
            await self._update_all_positions_price()

    async def _update_all_positions_price(self):
        """계좌 보유 종목 ↔ DB 포지션 — 키움 kt00004 API(현재가·매입·평가손익) 동기화."""
        try:
            holdings_map, balance = await self._fetch_balance_holdings()
            if balance and balance.get("_error"):
                logger.debug(
                    f"🛡️ [STOP_LOSS] 잔고 API 실패 — 가격 동기화 생략 ({balance.get('_error_msg', '')})"
                )
                return
            account_codes = set(holdings_map.keys())
            if balance:
                self._last_balance_ok_at = now_kst()
                self._last_account_codes = set(account_codes)
            for db in get_db():
                session: Session = db
                positions = session.query(Position).filter(Position.status == "HOLDING").all()
                if not positions:
                    logger.debug("🛡️ [STOP_LOSS] 업데이트할 HOLDING 포지션이 없습니다.")
                    return

                logger.info(f"🛡️ [STOP_LOSS] {len(positions)}개 포지션 API 동기화 중...")
                from utils.eval_pnl import apply_holding_to_position, calc_profit_for_position
                from api.api_rate_limiter import api_rate_limiter

                for idx, position in enumerate(positions, 1):
                    try:
                        code = KiwoomAPI.normalize_stock_code(position.stock_code)
                        holding = holdings_map.get(code)
                        did_quote_api = False

                        if holding:
                            apply_holding_to_position(position, holding)
                            position.last_monitored = utc_now_naive()
                            # KRX 마감 후(NXT 연장): 잔고 cur_pr가 정규장 종가에 남을 수 있어
                            # 통합/NXT 시세로 현재가·손익을 한 번 더 맞춤
                            if (
                                is_stop_loss_monitoring_session()
                                and not is_krx_session()
                            ):
                                live_px = await self._get_current_price(position.stock_code)
                                did_quote_api = True
                                if live_px and live_px > 0:
                                    pl, rate = calc_profit_for_position(position, live_px)
                                    position.current_price = live_px
                                    position.current_profit_loss = pl
                                    position.current_profit_loss_rate = rate
                            logger.debug(
                                f"🛡️ [STOP_LOSS] API 동기화 — {position.stock_name}: "
                                f"{position.current_profit_loss:+,}원 ({position.current_profit_loss_rate:+.2f}%)"
                            )
                        elif code not in account_codes:
                            logger.debug(
                                f"🛡️ [STOP_LOSS] 계좌 미보유 — DB 값 유지 ({position.stock_name}, {code})"
                            )
                        elif not is_stop_loss_monitoring_session():
                            logger.debug(
                                f"🛡️ [STOP_LOSS] 모니터외 — DB 값 유지 ({position.stock_name})"
                            )
                        else:
                            current_price = await self._get_current_price(position.stock_code)
                            did_quote_api = True
                            if current_price and current_price > 0:
                                pl, rate = calc_profit_for_position(position, current_price)
                                position.current_price = current_price
                                position.current_profit_loss = pl
                                position.current_profit_loss_rate = rate
                                position.last_monitored = utc_now_naive()
                            else:
                                logger.info(
                                    f"🛡️ [STOP_LOSS] 현재가 미확인 — DB 값 유지 ({position.stock_name})"
                                )

                        # 종목별 시세 API를 친 경우에만 간격 — 고정 5초는 대시보드 타임아웃 유발
                        if did_quote_api and idx < len(positions):
                            gap = float(getattr(api_rate_limiter, "min_call_interval", 0.25) or 0.25)
                            await asyncio.sleep(max(0.15, min(gap, 1.0)))
                    except Exception as e:
                        logger.error(f"🛡️ [STOP_LOSS] 포지션 동기화 오류 (ID: {position.id}): {e}")

                session.commit()
                logger.info(f"🛡️ [STOP_LOSS] {len(positions)}개 포지션 API 동기화 완료")
                break
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 포지션 동기화 중 오류: {e}")
            import traceback
            logger.error(f"🛡️ [STOP_LOSS] 스택 트레이스: {traceback.format_exc()}")

    async def _sync_position_from_api(self, position_id: int, holding: dict):
        """키움 잔고 → DB 포지션 (체결 이력 우선, 현재가·손익은 API)."""
        from utils.position_buy_fills import reconcile_position_buy_with_fills

        try:
            for db in get_db():
                session: Session = db
                position = session.query(Position).filter(Position.id == position_id).first()
                if position:
                    reconcile_position_buy_with_fills(session, position, holding)
                    position.last_monitored = utc_now_naive()
                    session.commit()
                break
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] API 포지션 동기화 오류: {e}")
    
    @staticmethod
    def _holdings_qty_map(balance: Optional[dict]) -> Dict[str, int]:
        """계좌 잔고 → {정규화 종목코드: 수량}."""
        out: Dict[str, int] = {}
        if not balance or balance.get("_error"):
            return out
        for h in balance.get("stk_acnt_evlt_prst") or []:
            code = KiwoomAPI.normalize_stock_code(h.get("stk_cd", ""))
            try:
                qty = int(str(h.get("qty", "0")).replace(",", "") or "0")
            except (TypeError, ValueError):
                qty = 0
            if code and qty > 0:
                out[code] = qty
        return out

    @staticmethod
    def _holdings_sellable_map(balance: Optional[dict]) -> Dict[str, Optional[int]]:
        """계좌 잔고 → {코드: 매도가능수량 또는 None(필드 없음)}."""
        out: Dict[str, Optional[int]] = {}
        if not balance or balance.get("_error"):
            return out
        for h in balance.get("stk_acnt_evlt_prst") or []:
            code = KiwoomAPI.normalize_stock_code(h.get("stk_cd", ""))
            if not code:
                continue
            if "sellable_qty" in h and h.get("sellable_qty") not in (None, ""):
                out[code] = _parse_kiwoom_int(h.get("sellable_qty"))
            else:
                out[code] = None
        return out

    @staticmethod
    def _open_sell_locked_qty(stock_code: str, unfilled_items: Optional[List[dict]]) -> int:
        code = KiwoomAPI.normalize_stock_code(stock_code or "")
        if not code:
            return 0
        total = 0
        for item in unfilled_items or []:
            if KiwoomAPI.normalize_stock_code(item.get("stk_cd") or "") != code:
                continue
            if not is_unfilled_sell_side(item):
                continue
            total += max(0, int(item.get("oso_qty") or 0))
        return total

    async def _fetch_unfilled_sells(self, *, force: bool = False) -> Tuple[List[dict], bool]:
        """매도 미체결 목록. (items, ok) — 조회 실패 시 ok=False."""
        now = time.monotonic()
        cached = getattr(self, "_unfilled_sells_cache", None)
        if not force and cached and now - cached[0] < 8.0:
            return cached[1], cached[2]
        try:
            result = await self.kiwoom_api.get_unfilled_orders(trde_tp="1")
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] 미체결 조회 실패: {e}")
            return [], False
        ok = bool(result.get("success"))
        items = list(result.get("items") or []) if ok else []
        self._unfilled_sells_cache = (now, items, ok)
        return items, ok

    @staticmethod
    def _sell_order_age_minutes(sell: SellOrder) -> float:
        ref = sell.ordered_at or sell.created_at
        if not ref:
            return 9999.0
        return (utc_now_naive() - ref).total_seconds() / 60.0

    def _reconcile_sell_order_hygiene(self, session: Session, holdings: Dict[str, int]) -> int:
        """중복·만료 매도 주문 정리 → 익절 등 신규 주문 가능하게."""
        changed = 0
        open_sells = session.query(SellOrder).filter(
            SellOrder.status.in_(("PENDING", "ORDERED")),
        ).order_by(SellOrder.created_at.asc()).all()

        by_pos: Dict[int, List[SellOrder]] = {}
        for sell in open_sells:
            by_pos.setdefault(sell.position_id, []).append(sell)
        for sells in by_pos.values():
            if len(sells) <= 1:
                continue
            # ORDERED는 키움 원주문이 살아 있을 수 있어 DB만 취소하지 않는다.
            for sell in sells[:-1]:
                if sell.status == "PENDING" and not str(sell.sell_order_id or "").strip():
                    sell.status = "CANCELLED"
                    changed += 1
                    logger.info(f"🛡️ [RECONCILE] 중복 PENDING 취소 — {sell.stock_name} #{sell.id}")

        for sell in session.query(SellOrder).filter(
            SellOrder.status.in_(("PENDING", "ORDERED")),
        ).all():
            age = self._sell_order_age_minutes(sell)

            # 오래된 PENDING (미접수)만 DB 취소. ORDERED stale은 키움 취소 없이 건드리지 않음.
            if sell.status == "PENDING" and age >= STALE_SELL_ORDER_MINUTES:
                sell.status = "CANCELLED"
                changed += 1
                logger.warning(f"🛡️ [RECONCILE] 만료 PENDING 취소 — {sell.stock_name} #{sell.id}")
                continue
        return changed

    async def reconcile_after_manual_sell(self) -> None:
        """수동 청산 직후 계좌·포지션·매수슬롯 동기화."""
        try:
            await self._reconcile_sell_orders_and_holdings()
            from utils.auto_trade_engine import prune_stale_buy_slot_reservations
            for db in get_db():
                n = prune_stale_buy_slot_reservations(db)
                if n:
                    db.commit()
                    logger.info(f"🛡️ [STOP_LOSS] 수동청산 후 만료 매수 신호 {n}건 정리")
                break
            await self.sync_holdings_from_api(force=True)
        except Exception as e:
            logger.warning(f"🛡️ [STOP_LOSS] 수동청산 후 동기화 실패: {e}")

    async def _reconcile_sell_orders_and_holdings(self):
        """키움 계좌 잔고 기준으로 매도 체결 확정 및 포지션 DB 동기화."""
        try:
            account_number = (
                Config.KIWOOM_MOCK_ACCOUNT_NUMBER
                if Config.KIWOOM_USE_MOCK_ACCOUNT
                else Config.KIWOOM_ACCOUNT_NUMBER
            )
            balance = await self.kiwoom_api.get_account_balance(account_number)
            from utils.eval_pnl import apply_holding_to_position, holdings_by_code

            holdings_map = holdings_by_code(balance)
            holdings = {
                code: _parse_kiwoom_int(h.get("qty"))
                for code, h in holdings_map.items()
            }
            if balance.get("_error"):
                logger.debug(f"🛡️ [RECONCILE] 계좌 조회 실패 — 동기화 생략 ({balance.get('_error_msg', '')})")
                return

            unfilled_items, unfilled_ok = await self._fetch_unfilled_sells(force=True)

            for db in get_db():
                session: Session = db
                hygiene = self._reconcile_sell_order_hygiene(session, holdings)
                if hygiene:
                    logger.info(f"🛡️ [RECONCILE] 매도 주문 정리 {hygiene}건")

                dup_cleared = _collapse_duplicate_holdings(session)
                if dup_cleared:
                    logger.info(f"🛡️ [RECONCILE] 중복 HOLDING 정리 {dup_cleared}건")

                completed_closed = self._close_positions_by_completed_sell_qty(session)
                if completed_closed:
                    logger.info(
                        f"🛡️ [RECONCILE] 완료 매도수량 기준 포지션 종료 "
                        f"{completed_closed}건"
                    )

                ordered_sells = session.query(SellOrder).filter(
                    SellOrder.status == "ORDERED",
                ).order_by(SellOrder.ordered_at.asc()).all()

                for sell in ordered_sells:
                    pos = session.query(Position).filter(Position.id == sell.position_id).first()
                    if not pos:
                        continue
                    code = KiwoomAPI.normalize_stock_code(sell.stock_code)
                    acct_qty = holdings.get(code, 0)
                    locked = self._open_sell_locked_qty(code, unfilled_items) if unfilled_ok else 0

                    if acct_qty <= 0:
                        # 미체결이 남아 있거나 조회 실패면 전량 확정 보류
                        if not unfilled_ok or locked > 0:
                            logger.info(
                                f"🛡️ [RECONCILE] 전량확정 보류 — {pos.stock_name} "
                                f"(잔고0, 미체결잠금={locked}, 조회ok={unfilled_ok})"
                            )
                            if pos.status != "HOLDING":
                                pos.status = "HOLDING"
                                pos.sell_time = None
                            continue
                        # 기본 매도 확정 처리
                        self._finalize_sell_in_session(session, sell, pos)
                        _sell_px_str = _sell_price_tag(sell, pos)
                        _reason_ko = _sell_reason_display(sell.sell_reason, sell)
                        log_activity(
                            "SELL",
                            f"매도 체결 확정 — {pos.stock_name} {sell.sell_quantity}주{_sell_px_str} ({_reason_ko})",
                            "info",
                            stock_code=pos.stock_code,
                            reason=sell.sell_reason,
                        )
                        logger.info(f"🛡️ [RECONCILE] 매도 확정 — {pos.stock_name} ({code})")
                        snap = sell_fill_snapshot(sell, pos)
                        asyncio.create_task(notify_sell_filled_async(snap, remaining_qty=None))

                        # 추가 방어: 계좌 잔고가 0인데도 기존 COMPLETED 매도 합계가
                        # 포지션의 매수 수량보다 작을 경우, 누락된 체결을 보정합니다.
                        try:
                            from utils.position_sell_backfill import _infer_sell_price
                            # 이미 확정된 COMPLETED 매도 합계
                            completed_rows = session.query(SellOrder).filter(
                                SellOrder.position_id == pos.id,
                                SellOrder.status == "COMPLETED",
                            ).all()
                            completed_total = sum(int(r.sell_quantity or 0) for r in completed_rows)
                            orig_qty = int(pos.buy_quantity or 0)
                            missing = orig_qty - completed_total
                            if missing > 0:
                                # 기존 COMPLETED 레코드의 수량을 보정(증가) — 새 레코드 추가 대신 업데이트
                                # 최신 COMPLETED 레코드를 선택하여 수량을 증가시킵니다.
                                latest_done = None
                                if completed_rows:
                                    # completed_rows may not be ordered; pick most recent by completed_at
                                    try:
                                        latest_done = sorted(
                                            completed_rows,
                                            key=lambda r: (r.completed_at or utc_now_naive()),
                                            reverse=True,
                                        )[0]
                                    except Exception:
                                        latest_done = completed_rows[-1]
                                if latest_done:
                                    price = int(latest_done.sell_price or _infer_sell_price(pos) or 0)
                                    old_qty = int(latest_done.sell_quantity or 0)
                                    new_qty = old_qty + missing
                                    latest_done.sell_quantity = new_qty
                                    latest_done.sell_amount = price * new_qty
                                    # 손익 재계산
                                    if pos.buy_price:
                                        latest_done.profit_loss = (price - pos.buy_price) * new_qty
                                        try:
                                            latest_done.profit_loss_rate = (price - pos.buy_price) / pos.buy_price * 100
                                        except Exception:
                                            latest_done.profit_loss_rate = None
                                    # 포지션 손익 갱신(추정)
                                    try:
                                        pos.current_profit_loss = int((pos.current_profit_loss or 0) + ((price - (pos.buy_price or 0)) * missing)) if pos.buy_price else pos.current_profit_loss
                                    except Exception:
                                        pass
                                    # 상세에 보정 이력 추가(최대 200자)
                                    note = (latest_done.sell_reason_detail or "") + " · 자동 보정: COMPLETED 레코드 수량 증가"
                                    latest_done.sell_reason_detail = note[:200]
                                    session.commit()
                                    logger.info(
                                        f"🛡️ [RECONCILE] 기존 COMPLETED 레코드 수량 보정 — {pos.stock_name} +{missing}주 (새 합계 {new_qty}주 @ {price})"
                                    )
                                    snap2 = sell_fill_snapshot(latest_done, pos)
                                    asyncio.create_task(notify_sell_filled_async(snap2, remaining_qty=None))
                                else:
                                    # 안전망: 만약 completed_rows가 비어있다면 기존 방식으로 새 레코드 생성
                                    price = int(_infer_sell_price(pos) or 0)
                                    backfill = SellOrder(
                                        position_id=pos.id,
                                        stock_code=pos.stock_code,
                                        stock_name=pos.stock_name,
                                        sell_price=price,
                                        sell_quantity=missing,
                                        sell_amount=price * missing,
                                        sell_reason=sell.sell_reason or "MANUAL",
                                        sell_reason_detail=(
                                            (sell.sell_reason_detail or "") + " · 자동 보정(대체): 계좌 잔고 0으로 누락분 생성"
                                        )[:200],
                                        profit_loss=(price - (pos.buy_price or 0)) * missing if pos.buy_price else None,
                                        profit_loss_rate=(
                                            ((price - (pos.buy_price or 0)) / pos.buy_price * 100) if pos.buy_price else None
                                        ),
                                        status="COMPLETED",
                                        created_at=utc_now_naive(),
                                        ordered_at=utc_now_naive(),
                                        completed_at=utc_now_naive(),
                                    )
                                    session.add(backfill)
                                    if backfill.profit_loss is not None:
                                        pos.current_profit_loss = int((pos.current_profit_loss or 0) + backfill.profit_loss)
                                    session.commit()
                                    logger.info(
                                        f"🛡️ [RECONCILE] 누락된 COMPLETED 보정(대체) 생성 — {pos.stock_name} {missing}주 @ {price}"
                                    )
                                    snap2 = sell_fill_snapshot(backfill, pos)
                                    asyncio.create_task(notify_sell_filled_async(snap2, remaining_qty=None))
                        except Exception as e:
                            logger.error(f"🛡️ [RECONCILE] COMPLETED 보정 실패: {e}")
                    elif acct_qty < max(int(pos.buy_quantity or 0), self._ladder_pre_sell_qty(pos, sell)):
                        # buy_quantity 는 부분체결 확정 때마다 계좌 수량으로 재동기화되므로
                        # 완료 매도 누계를 다시 빼면 2번째 부분매도부터 0주가 된다 — 감소분 기준, 주문수량 상한.
                        # 매수사다리는 감시 루프가 먼저 buy_quantity 를 줄여도 매도 직전 보유수량으로 판정한다.
                        base_qty = max(int(pos.buy_quantity or 0), self._ladder_pre_sell_qty(pos, sell))
                        sold_qty = max(0, base_qty - int(acct_qty))
                        if int(sell.sell_quantity or 0) > 0:
                            sold_qty = min(sold_qty, int(sell.sell_quantity))
                        if sold_qty <= 0:
                            logger.warning(
                                f"🛡️ [RECONCILE] 매도수량 0 — 완료 매도 누계가 포지션 수량과 일치 "
                                f"({pos.stock_name}, 매수 {pos.buy_quantity}주, 계좌 {acct_qty}주)"
                            )
                            continue
                        age_min = self._sell_order_age_minutes(sell)
                        # 키움 미체결이 남아 있으면 qty 감소만으로 부분체결 확정하지 않음
                        if not unfilled_ok or locked > 0:
                            logger.info(
                                f"🛡️ [RECONCILE] 부분체결 보류 — {pos.stock_name} "
                                f"차이 {sold_qty}주 · 미체결잠금 {locked}주 "
                                f"(조회ok={unfilled_ok})"
                            )
                            if int(pos.buy_quantity or 0) != acct_qty:
                                pos.buy_quantity = acct_qty
                            if pos.status != "HOLDING":
                                pos.status = "HOLDING"
                                pos.sell_time = None
                            continue
                        # 접수 직후 잔고 미반영·오차로 극소량만 줄어든 경우 부분체결로 확정하지 않음
                        # (에스씨디: 전량매도 접수 후 5주만 감소 → 5주 부분확정 → 잔량 재매도 800033)
                        min_wait_min = 0.75  # 45초
                        tiny = sold_qty < max(10, int((pos.buy_quantity or 0) * 0.02))
                        if age_min < min_wait_min and tiny:
                            logger.info(
                                f"🛡️ [RECONCILE] 부분체결 보류 — {pos.stock_name} "
                                f"차이 {sold_qty}주 · 경과 {age_min*60:.0f}초 (잔고 반영 대기)"
                            )
                            if pos.status != "HOLDING":
                                pos.status = "HOLDING"
                                pos.sell_time = None
                            continue
                        sell.sell_quantity = sold_qty
                        sell.sell_amount = int((sell.sell_price or pos.current_price or pos.buy_price) * sold_qty)
                        if sell.profit_loss is not None:
                            # 수량 정정 시 손익 재계산
                            sell.profit_loss = None
                        self._finalize_sell_in_session(session, sell, pos)
                        pos.status = "HOLDING"
                        pos.sell_time = None
                        h = holdings_map.get(code)
                        if h:
                            apply_holding_to_position(pos, h)
                        else:
                            pos.buy_quantity = acct_qty
                        log_activity(
                            "SELL",
                            f"부분 매도 확정 — {pos.stock_name} {sold_qty}주{_sell_price_tag(sell, pos)} "
                            f"({_sell_reason_display(sell.sell_reason, sell)}), 잔량 {acct_qty}주",
                            "info",
                            stock_code=pos.stock_code,
                            reason=sell.sell_reason,
                        )
                        logger.info(f"🛡️ [RECONCILE] 부분 매도 — {pos.stock_name} 잔량 {acct_qty}주")
                        snap = sell_fill_snapshot(sell, pos)
                        asyncio.create_task(notify_sell_filled_async(snap, remaining_qty=acct_qty))
                    else:
                        # 계좌에 아직 전량 보유 → 체결 대기, 포지션 HOLDING 유지
                        if pos.status != "HOLDING":
                            pos.status = "HOLDING"
                            pos.sell_time = None
                            logger.info(f"🛡️ [RECONCILE] 매도 대기 — {pos.stock_name} HOLDING 복구 ({acct_qty}주)")

                # 계좌 보유 ↔ DB HOLDING 동기화 (청산된 옛 포지션은 복구하지 않음)
                for code, acct_qty in holdings.items():
                    holding_rows = _holding_rows_for_code(session, code)
                    if holding_rows:
                        h = holdings_map.get(code)
                        for pos in holding_rows:
                            if h:
                                apply_holding_to_position(pos, h)
                            elif pos.buy_quantity != acct_qty:
                                pos.buy_quantity = acct_qty
                        continue

                    pending_for_code = [
                        s for s in session.query(SellOrder).filter(
                            SellOrder.status == "ORDERED",
                        ).all()
                        if KiwoomAPI.normalize_stock_code(s.stock_code) == code
                    ]
                    locked = self._open_sell_locked_qty(code, unfilled_items) if unfilled_ok else 0
                    target = None
                    if pending_for_code:
                        target = session.query(Position).filter(
                            Position.id == pending_for_code[-1].position_id,
                        ).first()
                    else:
                        # HOLDING 없고 계좌 잔량 있음 — 잘못된 MARKET_CLOSE 등 복구
                        candidates = [
                            p for p in session.query(Position).order_by(Position.id.desc()).all()
                            if KiwoomAPI.normalize_stock_code(p.stock_code) == code
                            and p.status != "HOLDING"
                            and remaining_position_quantity(session, p) > 0
                        ]
                        target = candidates[0] if candidates else None

                    if not target or target.status == "HOLDING":
                        continue

                    target.status = "HOLDING"
                    target.sell_time = None
                    h = holdings_map.get(code)
                    if h:
                        apply_holding_to_position(target, h)
                    else:
                        target.buy_quantity = acct_qty
                    reason_note = (
                        "ORDERED 매도 미체결" if pending_for_code
                        else ("키움 미체결 잠금" if locked > 0 else "계좌 잔량 재확인")
                    )
                    log_activity(
                        "SELL",
                        f"매도 대기 포지션 복구 — {target.stock_name} {acct_qty}주 ({reason_note})",
                        "warn",
                        stock_code=target.stock_code,
                    )
                    logger.warning(
                        f"🛡️ [RECONCILE] 매도 대기 포지션 복구 — {target.stock_name} ({code}) "
                        f"{acct_qty}주 ({reason_note})"
                    )

                cleared = self._reconcile_account_cleared_holdings(session, holdings)
                if cleared:
                    logger.info(f"🛡️ [RECONCILE] 계좌 미보유 포지션 정리 {cleared}건")

                session.commit()
                break
        except Exception as e:
            logger.error(f"🛡️ [RECONCILE] 매도/잔고 동기화 오류: {e}")

    def _reconcile_account_cleared_holdings(
        self, session: Session, holdings: Dict[str, int],
    ) -> int:
        """DB HOLDING인데 키움 계좌에 없음 → 청산 상태로 정리."""
        closed = 0
        needed = _required_missing_confirms()
        for pos in session.query(Position).filter(Position.status == "HOLDING").all():
            code = KiwoomAPI.normalize_stock_code(pos.stock_code)
            if holdings.get(code, 0) > 0:
                self._account_missing_strikes.pop(pos.id, None)
                continue

            open_sells = session.query(SellOrder).filter(
                SellOrder.position_id == pos.id,
                SellOrder.status.in_(("PENDING", "ORDERED")),
            ).order_by(SellOrder.created_at.asc()).all()

            # 매수 직후 잔고 API 미반영 → 앱 매도 없이 MANUAL_SELL 오판 방지.
            # ORDERED 매도가 있으면 실제 청산 확정이므로 유예·연속확인을 건너뛴다.
            has_ordered_sell = any(s.status == "ORDERED" for s in open_sells)
            if not has_ordered_sell and _within_buy_settle_grace(pos):
                age = _buy_age_seconds(pos)
                grace = int(getattr(Config, "BUY_SETTLE_GRACE_SECONDS", 300) or 300)
                self._account_missing_strikes.pop(pos.id, None)
                logger.info(
                    f"🛡️ [RECONCILE] 매수 직후 유예 — {pos.stock_name} "
                    f"({age:.0f}s < {grace}s, 잔고 미반영 가능)"
                )
                continue

            if not has_ordered_sell:
                strikes = self._account_missing_strikes.get(pos.id, 0) + 1
                self._account_missing_strikes[pos.id] = strikes
                if strikes < needed:
                    logger.info(
                        f"🛡️ [RECONCILE] 계좌 미보유 확인 대기 — {pos.stock_name} "
                        f"({strikes}/{needed}회, 앱 매도 없음)"
                    )
                    continue

            finalized = False
            for sell in open_sells:
                if sell.status == "ORDERED":
                    self._finalize_sell_in_session(session, sell, pos)
                    _sell_px_str = _sell_price_tag(sell, pos)
                    _reason_ko = _sell_reason_display(sell.sell_reason, sell)
                    log_activity(
                        "SELL",
                        f"매도 체결 확정 — {pos.stock_name} {sell.sell_quantity}주{_sell_px_str} ({_reason_ko})",
                        "info",
                        stock_code=pos.stock_code,
                        reason=sell.sell_reason,
                    )
                    logger.info(f"🛡️ [RECONCILE] 계좌 청산 확정 — {pos.stock_name} ({code})")
                    snap = sell_fill_snapshot(sell, pos)
                    asyncio.create_task(notify_sell_filled_async(snap))
                    closed += 1
                    finalized = True
                    break
                sell.status = "CANCELLED"
                logger.info(f"🛡️ [RECONCILE] 미체결 PENDING 취소 — {pos.stock_name} #{sell.id}")

            if finalized:
                self._account_missing_strikes.pop(pos.id, None)
                continue

            last_done = session.query(SellOrder).filter(
                SellOrder.position_id == pos.id,
                SellOrder.status == "COMPLETED",
            ).order_by(SellOrder.completed_at.desc()).first()

            if last_done:
                pos.status = coarse_position_status(last_done.sell_reason)
                pos.sell_time = last_done.completed_at or utc_now_naive()
                _dp_str = _sell_price_tag(last_done, pos)
                _reason_ko = _sell_reason_display(last_done.sell_reason, last_done)
                detail = f"계좌 미보유 — DB 정리 ({pos.stock_name}{_dp_str} → {_reason_ko})"
            else:
                pos.status = "MANUAL_SELL"
                pos.sell_time = utc_now_naive()
                detail = (
                    f"계좌 청산 확인 — {pos.stock_name} "
                    f"(앱 매도 기록 없음, 연속 {needed}회 미보유)"
                )
                from utils.position_sell_backfill import ensure_completed_sell_order
                ensure_completed_sell_order(
                    session,
                    pos,
                    sell_reason="MANUAL",
                    sell_reason_detail=(
                        f"계좌 미보유 동기화 — 키움 잔고 기준 청산 "
                        f"(연속 {needed}회 확인)"
                    ),
                    completed_at=pos.sell_time,
                )

            self._account_missing_strikes.pop(pos.id, None)
            log_activity("SELL", detail, "info", stock_code=pos.stock_code)
            logger.info(f"🛡️ [RECONCILE] {detail}")
            try:
                from utils.ma1592 import release_ma1592_ledger_if_flat
                release_ma1592_ledger_if_flat(session, pos.stock_code)
            except Exception:
                pass
            closed += 1

        return closed

    @staticmethod
    def _ladder_pre_sell_qty(pos: Position, sell: SellOrder) -> int:
        """매수사다리 부분매도의 매도 직전 보유수량 (해당 매도 주문일 때만, 아니면 0)."""
        if str(getattr(pos, "strategy_key", "") or "") != "rsi_ladder":
            return 0
        try:
            from utils.rsi_ladder import get_ladder_store

            plan = get_ladder_store().open_plan_for(str(pos.stock_code or ""))
            pending = (plan or {}).get("pending_sell") or {}
            if pending.get("status") != "SENT" or not pending.get("sent_utc"):
                return 0
            sent = datetime.fromisoformat(str(pending["sent_utc"]))
            if sell.created_at and sell.created_at < sent - timedelta(seconds=10):
                return 0
            return int(pending.get("pre_hold") or 0)
        except Exception:
            return 0

    @staticmethod
    def _finalize_sell_in_session(session: Session, sell: SellOrder, pos: Position):
        """매도 체결 확정 — SellOrder COMPLETED, Position 청산 상태."""
        from utils.position_sell_backfill import effective_sell_price, _infer_sell_price

        qty = int(sell.sell_quantity or 0)
        px = effective_sell_price(
            sell,
            buy_price=pos.buy_price,
            fallback_price=_infer_sell_price(pos),
        )
        if px and (not sell.sell_price or int(sell.sell_price) <= 0):
            sell.sell_price = int(px)
            if qty > 0:
                sell.sell_amount = int(px) * qty
            if pos.buy_price and qty:
                sell.profit_loss = (int(px) - pos.buy_price) * qty
                try:
                    sell.profit_loss_rate = (int(px) - pos.buy_price) / pos.buy_price * 100
                except Exception:
                    pass
        if sell.status != "COMPLETED":
            sell.status = "COMPLETED"
            sell.completed_at = utc_now_naive()
        pos.status = coarse_position_status(sell.sell_reason)
        pos.sell_time = sell.completed_at or utc_now_naive()
        if sell.profit_loss is None and pos.buy_price and sell.sell_price:
            sell.profit_loss = (sell.sell_price - pos.buy_price) * sell.sell_quantity
        session.flush()
        try:
            from utils.ma1592 import release_ma1592_ledger_if_flat
            release_ma1592_ledger_if_flat(session, pos.stock_code)
        except Exception:
            pass

    @staticmethod
    def _close_positions_by_completed_sell_qty(session: Session) -> int:
        """완료 매도 합계가 전체 매수 체결량 이상이면 HOLDING을 종료한다."""
        closed = 0
        for pos in session.query(Position).filter(Position.status == "HOLDING").all():
            buy_fills = session.query(PositionBuyFill).filter(
                PositionBuyFill.position_id == pos.id,
            ).all()
            bought_qty = sum(int(row.quantity or 0) for row in buy_fills)
            bought_qty = bought_qty or int(pos.buy_quantity or 0)
            sold_qty = sum(
                int(row.sell_quantity or 0)
                for row in session.query(SellOrder).filter(
                    SellOrder.position_id == pos.id,
                    SellOrder.status == "COMPLETED",
                ).all()
            )
            if bought_qty <= 0 or sold_qty < bought_qty:
                continue
            latest = session.query(SellOrder).filter(
                SellOrder.position_id == pos.id,
                SellOrder.status == "COMPLETED",
            ).order_by(SellOrder.completed_at.desc()).first()
            if not latest:
                continue
            pos.status = coarse_position_status(latest.sell_reason)
            pos.sell_time = latest.completed_at or utc_now_naive()
            log_activity(
                "SELL",
                f"완료 매도수량 기준 포지션 종료 — {pos.stock_name} "
                f"(매수 {bought_qty}주, 완료 매도 {sold_qty}주)",
                "warn",
                stock_code=pos.stock_code,
                reason=pos.status,
            )
            closed += 1
        if closed:
            session.flush()
        return closed

    async def _fetch_account_qty(
        self, stock_code: str, *, force_refresh: bool = False,
    ) -> Optional[int]:
        """계좌 보유 수량. 조회 실패 시 None."""
        try:
            account_number = (
                Config.KIWOOM_MOCK_ACCOUNT_NUMBER
                if Config.KIWOOM_USE_MOCK_ACCOUNT
                else Config.KIWOOM_ACCOUNT_NUMBER
            )
            balance = await self.kiwoom_api.get_account_balance(
                account_number, force_refresh=force_refresh,
            )
            # 실제 조회 실패 후 반환된 stale 잔고는 주문 수량 판단에 사용하지 않는다.
            if (
                not balance
                or balance.get("_error")
                or (force_refresh and balance.get("_stale"))
            ):
                return None
            code = KiwoomAPI.normalize_stock_code(stock_code or "")
            return int(self._holdings_qty_map(balance).get(code, 0) or 0)
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] 계좌 수량 조회 실패: {e}")
            return None
