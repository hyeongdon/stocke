"""매수 실행기 — 수량 산정·주문 실행(재시도)·체결가 반영·포지션/체결 기록."""
import logging
import asyncio
from datetime import datetime, timezone
from typing import Dict, Optional
from sqlalchemy.orm import Session
from core.models import PendingBuySignal, get_db, Position
from core.config import Config, get_account_mode
from utils.auto_trade_engine import (
    cap_buy_amount_by_cash,
    cash_reserve_pct,
    compute_buy_amount,
    compute_quantity,
    get_auto_trade_settings_sync,
    buy_order_route,
    parse_signal_meta,
)
from utils.auto_trade_activity_log import log_activity
from utils.datetime_kst import KST, as_kst, now_kst
from notifications.trade_alert import notify_buy_async, notify_buy_slot_blocked_async

logger = logging.getLogger(__name__)


class BuyFillMixin:
    """매수 주문 실행과 체결 기록 (BuyOrderExecutor 믹스인)."""

    async def execute_manual_avg_down(self, position_id: int) -> Dict:
        """사용자가 요청한 포지션당 1회 수동 물타기 주문."""
        from utils.position_buy_fills import (
            MANUAL_AVG_DOWN_NOTE,
            manual_avg_down_state,
            record_buy_fill,
        )

        position = None
        baseline = 0
        settings = get_auto_trade_settings_sync()
        pct = float(getattr(settings, "manual_avg_down_pct", 50.0) or 50.0)
        if pct <= 0 or pct > 1000:
            return {"success": False, "error": "물타기 비율은 0 초과 1000 이하로 설정하세요."}

        for db in get_db():
            session: Session = db
            position = session.query(Position).filter(Position.id == position_id).first()
            if not position or position.status != "HOLDING":
                return {"success": False, "error": "보유 중인 포지션을 찾을 수 없습니다."}
            state = manual_avg_down_state(
                session, position.id, int(position.actual_buy_amount or position.buy_amount or 0),
            )
            if state["done"]:
                return {"success": False, "error": "이 포지션은 이미 수동 물타기를 1회 실행했습니다."}
            baseline = int(state["baseline_amount"] or 0)
            break

        self.auto_trade_settings = settings
        if not position or baseline <= 0:
            return {"success": False, "error": "최초 매수금액을 확인할 수 없습니다."}
        if await self._has_pending_order(position.stock_code):
            return {"success": False, "error": "이 종목에 진행 중인 매수 주문이 있습니다."}

        current_price = await self._get_current_price(position.stock_code)
        if not current_price or current_price <= 0:
            return {"success": False, "error": "현재가를 조회할 수 없습니다."}

        planned_amount = int(baseline * pct / 100.0)
        sizing_price = self._buy_sizing_price(current_price, settings)
        quantity = compute_quantity(planned_amount, sizing_price)
        if quantity <= 0:
            return {"success": False, "error": "설정 비율로는 1주를 주문할 수 없습니다."}

        account_info = await self._get_account_info()
        if not account_info:
            return {"success": False, "error": "계좌 정보를 조회할 수 없습니다."}
        investable = int(account_info.get("investable_cash") or 0)
        capped_amount = cap_buy_amount_by_cash(planned_amount, investable)
        quantity = compute_quantity(capped_amount, sizing_price)
        if quantity <= 0:
            return {"success": False, "error": "주문 가능한 예수금이 부족합니다."}

        order_price, order_type, stex = buy_order_route(settings, current_price)
        if stex != "KRX" and order_price <= 0:
            return {"success": False, "error": "NXT/연장 매수 단가 없음"}
        result = await self.kiwoom_api.place_buy_order(
            stock_code=position.stock_code,
            quantity=quantity,
            price=order_price,
            order_type=order_type,
            dmst_stex_tp=stex,
        )
        if not result.get("success"):
            return {"success": False, "error": result.get("error") or "물타기 매수 주문 실패"}

        order_id = result.get("order_id", "")
        updated_position = await self._add_to_existing_position(
            position.stock_code, current_price, quantity, order_id,
        )
        if not updated_position:
            return {"success": False, "error": "물타기 주문 후 포지션을 갱신하지 못했습니다."}

        for db in get_db():
            session: Session = db
            record_buy_fill(
                session,
                position_id=updated_position.id,
                stock_code=updated_position.stock_code,
                stock_name=updated_position.stock_name,
                fill_type="ADD",
                price=current_price,
                quantity=quantity,
                order_quantity=quantity,
                order_id=order_id,
                planned_amount=planned_amount,
                sizing_method=getattr(settings, "sizing_method", None),
                note=MANUAL_AVG_DOWN_NOTE,
            )
            pos_row = session.query(Position).filter(Position.id == updated_position.id).first()
            if pos_row:
                cur_ord = int(getattr(pos_row, "order_quantity", None) or 0)
                pos_row.order_quantity = cur_ord + quantity if cur_ord > 0 else quantity
                session.commit()
            break

        order_kind = "시장가" if order_type == "3" else "지정가"
        message = (
            f"수동 물타기 주문 성공({order_kind}) {position.stock_name} "
            f"{quantity}주 · 최초 매수금 {baseline:,}원의 {pct:g}%"
        )
        log_activity("BUY", message, "info", stock_code=position.stock_code, quantity=quantity)
        asyncio.create_task(notify_buy_async(
            stock_name=position.stock_name,
            stock_code=position.stock_code,
            quantity=quantity,
            price=current_price,
            is_add_buy=True,
            order_id=order_id,
            strategy=getattr(position, "strategy_key", None),
        ))
        return {
            "success": True,
            "message": message,
            "position_id": position_id,
            "quantity": quantity,
            "planned_amount": planned_amount,
            "effective_amount": quantity * current_price,
            "pct": pct,
        }
    
    async def _calculate_buy_quantity(
        self,
        stock_code: str,
        current_price: int,
        change_rate: Optional[float] = None,
        is_add_buy: bool = False,
        strategy_key: Optional[str] = None,
        entry_leg: int = 1,
        stop_price: Optional[int] = None,
        suggested_qty: Optional[int] = None,
        detail: Optional[Dict] = None,
    ) -> tuple[int, int]:
        """매수 수량 계산 (FIXED / PYRAMIDING, 추가매수 포함).

        detail이 주어지면 실패 사유 문구용 정보(sizing_price, 종가배팅 분할 예산)를 채운다.

        Returns:
            (quantity, effective_buy_amount)
        """
        try:
            if not self.auto_trade_settings:
                logger.error("💰 [BUY_EXECUTOR] 자동매매 설정이 없습니다.")
                return 0, 0

            account_info = await self._get_account_info()
            if not account_info:
                logger.warning("💰 [BUY_EXECUTOR] 수량 계산 — 계좌 정보 없음, 매수 보류")
                return 0, 0
            deposit = int(account_info.get("deposit") or 0)
            amount = compute_buy_amount(
                self.auto_trade_settings, change_rate, is_add_buy, deposit=deposit,
            )
            jongga_leg = 0
            jongga_total = 0
            jongga_split = False
            try:
                from utils.auto_trade_engine import (
                    effective_sangtta_buy_amount,
                    effective_breakout_buy_amount,
                    effective_jongga_buy_amount,
                    jongga_total_buy_amount,
                )
                from utils.jongga_engine import pig_split_enabled
                if strategy_key == "sangtta" and not is_add_buy:
                    amount = effective_sangtta_buy_amount(self.auto_trade_settings, deposit=deposit)
                elif strategy_key == "breakout" and not is_add_buy:
                    amount = effective_breakout_buy_amount(self.auto_trade_settings, deposit=deposit)
                elif strategy_key == "jongga":
                    jongga_leg = entry_leg if entry_leg else (2 if is_add_buy else 1)
                    amount = effective_jongga_buy_amount(
                        self.auto_trade_settings,
                        deposit=deposit,
                        entry_leg=jongga_leg,
                    )
                    jongga_total = jongga_total_buy_amount(self.auto_trade_settings, deposit=deposit)
                    jongga_split = pig_split_enabled(self.auto_trade_settings)
            except Exception:
                pass
            if strategy_key == "fractal" and not is_add_buy:
                # 프랙탈 전용 리스크 기반 수량 산출 플로우:
                # 1) 계좌 × 리스크%로 리스크 원화를 구함 → 1주당 리스크 = entry - stop
                # 2) risk_qty()가 주수(qty)를 반환(옵션으로 주수 상한(fractal_qty_cap) 적용)
                # 3) qty → 금액(amount_from_risk) 변환(amount_from_risk = qty * current_price)
                # 4) (새로 추가) 설정된 금액 상한(fractal_max_amount)이 있으면 그 금액으로 제한
                # 5) 또한 compute_buy_amount로 미리 계산된 baseline 'amount'와의 교차 제한을 적용(더 작은 쪽 선택)
                # 6) 이후 계좌 현금(investable_cash)으로 캡(capping)하고 최종 수량을 재계산
                from utils.ema_fractal import risk_qty
                risk_pct = float(getattr(self.auto_trade_settings, "fractal_risk_pct", None) or 0.5)
                qty_cap = int(getattr(self.auto_trade_settings, "fractal_qty_cap", None) or 0)
                qty = risk_qty(
                    deposit, risk_pct, int(current_price or 0), int(stop_price or 0), qty_cap=qty_cap,
                )
                # risk 기반으로 계산된 금액
                amount_from_risk = qty * int(current_price or 0) if qty > 0 else 0
                # 설정된 금액 상한(0=미적용)
                fractal_max_amount = int(getattr(self.auto_trade_settings, "fractal_max_amount", None) or 0)
                effective_amount = amount_from_risk
                if fractal_max_amount > 0:
                    effective_amount = min(effective_amount, fractal_max_amount)
                # 기존 compute_buy_amount로 계산된 'amount'는 전략별 기본 금액(예: 고정금액/비율 등)입니다.
                # 프랙탈은 리스크 기반 수량을 우선하지만, 추가로 기본 amount보다 초과하지 않도록 보수적으로 제한합니다.
                try:
                    effective_amount = min(effective_amount, int(amount or 0)) if amount and amount > 0 else effective_amount
                except Exception:
                    pass
                amount = int(effective_amount or 0)
            if strategy_key == "ma1592" and not is_add_buy:
                qty_hint = int(suggested_qty or 0)
                if qty_hint > 0 and current_price:
                    amount = qty_hint * int(current_price)
                else:
                    try:
                        from utils.ma1592 import params_from_settings, size_position
                        p = params_from_settings(self.auto_trade_settings)
                        max_invest = int(getattr(self.auto_trade_settings, "ma1592_max_invest_amount", None) or 0)
                        # stop ≈ entry * (1 - hard_break%) → ma15 근사 = stop / (1 - hard)
                        hard = float(p["hard_break_pct"]) / 100.0
                        ma15_approx = float(current_price or 0)
                        if stop_price and hard < 1.0:
                            ma15_approx = float(stop_price) / max(1e-9, (1.0 - hard))
                        sizing = size_position(
                            deposit,
                            int(current_price or 0),
                            ma15_approx,
                            risk_per_trade_pct=float(p["risk_per_trade_pct"]),
                            stop_pct=float(p["stop_pct"]),
                            hard_break_pct=float(p["hard_break_pct"]),
                            max_invest_amount=max_invest,
                            tp1_frac=float(p["tp1_frac"]),
                        )
                        qty_hint = int(sizing.get("qty") or 0)
                    except Exception:
                        qty_hint = 0
                    if qty_hint > 0 and current_price:
                        amount = qty_hint * int(current_price)
            if strategy_key == "ma1592" and is_add_buy:
                qty_hint = int(suggested_qty or 0)
                if qty_hint > 0 and current_price:
                    amount = qty_hint * int(current_price)
            if strategy_key == "rwm_bowl" and not is_add_buy:
                from utils.rwm_bowl import params_from_settings as rwm_params, size_position as rwm_size
                raw_acct = account_info.get("raw") or {}
                try:
                    equity = int(float(str(raw_acct.get("prsm_dpst_aset_amt") or 0).replace(",", "")))
                except (TypeError, ValueError):
                    equity = 0
                if equity <= 0:
                    equity = deposit
                sizing = rwm_size(
                    equity,
                    int(current_price or 0),
                    int(stop_price or 0),
                    rwm_params(self.auto_trade_settings),
                    max_invest_amount=int(
                        getattr(self.auto_trade_settings, "rwm_max_invest_amount", None) or 0
                    ),
                )
                qty_hint = int(sizing.get("qty") or 0)
                amount = qty_hint * int(current_price) if qty_hint > 0 and current_price else 0
            if strategy_key == "rsi_ladder":
                # 사다리 단계 수량 그대로 (시장가 여유 버퍼로 줄이지 않음), 현금 한도만 적용
                investable = int(account_info.get("investable_cash") or 0)
                px = int(current_price or 0)
                qty = min(int(suggested_qty or 0), investable // px) if px > 0 else 0
                if detail is not None:
                    detail.update(sizing_price=px)
                logger.info(f"💰 [BUY_EXECUTOR] 매수사다리 수량: {qty}주 (요청 {suggested_qty}, 가능 {investable:,}원)")
                return qty, qty * px
            investable = account_info.get("investable_cash", 0)
            capped = cap_buy_amount_by_cash(amount, investable)
            if capped < amount:
                pct = cash_reserve_pct(self.auto_trade_settings)
                logger.info(
                    f"💰 [BUY_EXECUTOR] 현금 보유 {pct:.0f}% 적용 — "
                    f"매수금액 {amount:,}→{capped:,}원 (가능 {investable:,}원)"
                )
            amount = capped
            sizing_price = self._buy_sizing_price(current_price, self.auto_trade_settings)
            quantity = compute_quantity(amount, sizing_price)

            # 종가배팅 분할 1차 금액이 1주 미만이어도 전체 예산(현금 캡 적용) 안이면 1주 매수
            jongga_total_capped = cap_buy_amount_by_cash(jongga_total, investable) if jongga_total else 0
            if (
                quantity < 1
                and jongga_split
                and jongga_leg == 1
                and sizing_price > 0
                and jongga_total_capped >= sizing_price
            ):
                logger.info(
                    f"💰 [BUY_EXECUTOR] 종가배팅 1차 분할 예산 {amount:,}원 < 1주 {sizing_price:,}원 "
                    f"— 전체 예산 {jongga_total_capped:,}원 내 1주 매수"
                )
                quantity = 1
                amount = sizing_price

            if detail is not None:
                detail.update(
                    sizing_price=sizing_price,
                    jongga_split=jongga_split,
                    jongga_leg=jongga_leg,
                    jongga_total=jongga_total_capped,
                )

            logger.info(
                f"💰 [BUY_EXECUTOR] 매수 수량: {quantity}주 "
                f"(금액={amount:,}원, 수량계산가={sizing_price:,}원, "
                f"add={is_add_buy}, 등락={change_rate})"
            )
            return quantity, int(amount or 0)

        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 매수 수량 계산 오류: {e}")
            return 0, 0
    
    async def _ladder_fok_fill(self, code: str, order_id: str, quantity: int, limit: int) -> Optional[int]:
        """접수 응답은 체결이 아니다. 재주문 없이 동일 주문번호의 전량 체결만 인정한다."""
        from utils.rsi_ladder import execution_avg_price

        if not order_id or quantity <= 0:
            return None
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(1)
            # ka10076의 ord_no는 검색 시작점이라 반환 목록에서 주문번호를 대조한다.
            result = await self.kiwoom_api.get_executions(sell_tp="2", stk_cd=code)
            if not result.get("success"):
                continue
            rows = [row for row in result.get("items") or []
                    if str(row.get("stk_cd") or "").strip().removeprefix("A") == code
                    and "매도" not in str(row.get("io_tp_nm") or "")]
            avg = execution_avg_price(rows, order_id, expected_qty=quantity)
            if avg and avg <= limit:
                return avg
        return None

    async def _execute_buy_order_with_retry(self, signal: PendingBuySignal, current_price: int, quantity: int):
        """재시도 포함 매수 주문 실행"""
        meta = parse_signal_meta(signal)
        ladder = meta.get("strategy") == "rsi_ladder"
        fok = ladder and ("ladder_fok_limit" in meta or "ladder_confirm_date" in meta)
        attempts = 1 if fok else self.max_retry_attempts
        for attempt in range(attempts):
            try:
                logger.info(f"💰 [BUY_EXECUTOR] 매수 주문 시도 {attempt + 1}/{self.max_retry_attempts} - {signal.stock_name}")
                
                # 키움 API로 매수 주문. NXT 연장은 시장가 미지원 → SOR+지정가
                order_price, order_type, stex = buy_order_route(
                    self.auto_trade_settings, current_price,
                    force_market=ladder,
                )
                if fok:
                    now = now_kst()
                    limit = int(meta.get("ladder_fok_limit") or 0)
                    created = datetime.fromisoformat(meta["ladder_confirm_utc"])
                    age = (now.astimezone(timezone.utc).replace(tzinfo=None) - created).total_seconds()
                    if (not meta.get("is_add_buy") or stex != "KRX" or not 0 < current_price <= limit
                            or not 0 < quantity <= int(meta.get("suggested_qty") or 0)
                            or not 0 <= age <= 120
                            or now.date().isoformat() != meta.get("ladder_confirm_date")
                            or not (9, 0) <= (now.hour, now.minute) < (15, 20)):
                        await self._update_signal_status(signal.id, "FAILED", "확인 매수 지정가 초과 또는 유효 시간 종료")
                        return
                    order_price, order_type = limit, "20"  # kt10000 보통(FOK)
                if stex != "KRX" and order_price <= 0:
                    await self._update_signal_status(
                        signal.id, "FAILED", "NXT/연장 매수 단가 없음",
                    )
                    return
                order_kind = "시장가" if order_type == "3" else (
                    f"{stex}지정가" if stex != "KRX" else "지정가"
                )
                if fok:
                    order_kind = "확인 지정가 FOK"
                result = await self.kiwoom_api.place_buy_order(
                    stock_code=signal.stock_code,
                    quantity=quantity,
                    price=order_price,
                    order_type=order_type,
                    dmst_stex_tp=stex,
                )
                
                if result.get("success"):
                    order_id = result.get("order_id", "")
                    if fok:
                        fill = await self._ladder_fok_fill(signal.stock_code, order_id, quantity, order_price)
                        if not fill:
                            await self._update_signal_status(
                                signal.id, "FAILED", f"FOK 전량 체결 미확인 · 주문번호 {order_id or '없음'} · 계좌 확인 필요",
                            )
                            return
                        current_price = fill
                    msg = (
                        f"매수 주문 성공({order_kind}) {signal.stock_name} "
                        f"{quantity}주 @ {current_price:,}원"
                    )
                    logger.info(f"💰 [BUY_EXECUTOR] {msg}")
                    log_activity("BUY", msg, "info", stock_code=signal.stock_code, quantity=quantity)
                    await self._update_signal_status(signal.id, "ORDERED", "", order_id)

                    is_add = bool(meta.get("is_add_buy"))
                    strategy = meta.get("strategy")
                    if not strategy and is_add:
                        for db in get_db():
                            pos = (
                                db.query(Position)
                                .filter(
                                    Position.stock_code == signal.stock_code,
                                    Position.status == "HOLDING",
                                )
                                .first()
                            )
                            if pos is not None:
                                strategy = getattr(pos, "strategy_key", None)
                            break
                    asyncio.create_task(notify_buy_async(
                        stock_name=signal.stock_name,
                        stock_code=signal.stock_code,
                        quantity=quantity,
                        price=current_price,
                        is_add_buy=is_add,
                        order_id=order_id,
                        strategy=strategy,
                    ))
                    
                    # 포지션 생성 또는 추가매수 반영
                    position = None
                    try:
                        if is_add:
                            position = await self._add_to_existing_position(
                                signal.stock_code,
                                current_price,
                                quantity,
                                order_id,
                                strategy_key=meta.get("strategy"),
                            )
                        else:
                            position = await self.stop_loss_manager.create_position_from_buy_signal(
                                signal_id=signal.id,
                                buy_price=current_price,
                                buy_quantity=quantity,
                                buy_order_id=order_id,
                            )
                        logger.info(f"💰 [BUY_EXECUTOR] 포지션 {'추가' if is_add else '생성'} — {signal.stock_name}")
                        
                        if position:
                            await self._record_buy_fill(
                                position, signal, current_price, quantity, order_id, is_add, meta,
                            )
                            await self._update_signal_status(signal.id, "FILLED", "")
                            # 추가매수는 _add_to_existing_position → _after_add_buy_followup에서 동기화
                            if not is_add:
                                asyncio.create_task(
                                    self._update_position_with_actual_price(position.id, signal.stock_code, 5)
                                )
                    except Exception as e:
                        logger.error(f"💰 [BUY_EXECUTOR] 포지션 생성 실패 - {signal.stock_name}: {e}")
                        log_activity("BUY", f"포지션 생성 실패 {signal.stock_name}: {e}", "error",
                                     stock_code=signal.stock_code)
                    
                    return
                else:
                    error_msg = result.get("error", "알 수 없는 오류")
                    logger.warning(f"💰 [BUY_EXECUTOR] 매수 주문 실패 (시도 {attempt + 1}): {error_msg}")
                    log_activity(
                        "BUY",
                        f"매수 실패({order_kind}) {signal.stock_name}: {error_msg}",
                        "error",
                        stock_code=signal.stock_code,
                    )
                    
                    if attempt < attempts - 1:
                        logger.info(f"💰 [BUY_EXECUTOR] {self.retry_delay_seconds}초 후 재시도")
                        await asyncio.sleep(self.retry_delay_seconds)
                    else:
                        await self._update_signal_status(signal.id, "FAILED", error_msg)
                        
            except Exception as e:
                logger.error(f"💰 [BUY_EXECUTOR] 매수 주문 실행 오류 (시도 {attempt + 1}): {e}")
                
                if attempt < attempts - 1:
                    await asyncio.sleep(self.retry_delay_seconds)
                else:
                    await self._update_signal_status(signal.id, "FAILED", str(e))
    
    async def _update_position_with_actual_price(self, position_id: int, stock_code: str, delay_seconds: int = 5):
        """주문 체결 후 실제 체결가로 포지션 업데이트"""
        try:
            # 체결 대기 시간
            await asyncio.sleep(delay_seconds)
            
            logger.info(f"💰 [BUY_EXECUTOR] 실제 체결가 조회 시작 - Position ID: {position_id}, 종목: {stock_code}")
            
            # 키움 API에서 보유종목 정보 조회 (주문 직후 캐시 스킵)
            account_number = Config.KIWOOM_MOCK_ACCOUNT_NUMBER if Config.KIWOOM_USE_MOCK_ACCOUNT else Config.KIWOOM_ACCOUNT_NUMBER
            from api.kiwoom_api import KiwoomAPI, _parse_kiwoom_int
            from utils.api_traffic_guard import APIPriority
            from utils.position_buy_fills import aggregate_buy_fills_from_rows, reconcile_position_buy_with_fills
            from core.models import PositionBuyFill

            norm_code = KiwoomAPI.normalize_stock_code(stock_code)
            target_holding = None
            expected_qty = 0

            for attempt in range(3):
                balance_data = await self.kiwoom_api.get_account_balance(
                    account_number,
                    priority=APIPriority.HIGH,
                    max_wait=12.0,
                    force_refresh=True,
                )

                if not balance_data or 'stk_acnt_evlt_prst' not in balance_data:
                    logger.warning(f"💰 [BUY_EXECUTOR] 보유종목 정보 조회 실패 - Position ID: {position_id}")
                    if attempt < 2:
                        await asyncio.sleep(3)
                        continue
                    return

                holdings = balance_data.get('stk_acnt_evlt_prst', [])
                target_holding = None
                for holding in holdings:
                    holding_code = KiwoomAPI.normalize_stock_code(holding.get('stk_cd', ''))
                    if holding_code == norm_code:
                        target_holding = dict(holding)
                        if balance_data.get("_cached") or balance_data.get("_stale"):
                            target_holding["_cached"] = True
                            if balance_data.get("_stale"):
                                target_holding["_stale"] = True
                        break

                if not target_holding:
                    logger.warning(
                        f"💰 [BUY_EXECUTOR] 보유종목에서 찾을 수 없음 - 종목: {stock_code} "
                        f"(재시도 {attempt + 1}/3)"
                    )
                    if attempt < 2:
                        await asyncio.sleep(3)
                        continue
                    return

                for db in get_db():
                    session: Session = db
                    rows = (
                        session.query(PositionBuyFill)
                        .filter(PositionBuyFill.position_id == position_id)
                        .all()
                    )
                    agg = aggregate_buy_fills_from_rows(rows)
                    expected_qty = int((agg or {}).get("quantity") or 0)
                    break

                api_qty = _parse_kiwoom_int(target_holding.get("qty"))
                if expected_qty > 0 and api_qty < expected_qty and attempt < 2:
                    logger.info(
                        f"💰 [BUY_EXECUTOR] 잔고 수량 미반영({api_qty}<{expected_qty}) — "
                        f"3초 후 재조회 ({attempt + 1}/3)"
                    )
                    await asyncio.sleep(3)
                    continue
                break

            if not target_holding:
                return

            for db in get_db():
                session: Session = db
                position = session.query(Position).filter(Position.id == position_id).first()
                if position:
                    old_price = position.buy_price
                    old_amt = position.actual_buy_amount or position.buy_amount
                    reconcile_position_buy_with_fills(session, position, target_holding)
                    session.commit()
                    logger.info(
                        f"💰 [BUY_EXECUTOR] 키움 API 포지션 동기화 — {position.stock_name}: "
                        f"매입가 {old_price:,}→{position.buy_price:,}원, "
                        f"매입금액 {old_amt:,}→{position.buy_amount:,}원"
                    )
                break
                
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 실제 체결가 업데이트 오류 - Position ID: {position_id}, 오류: {e}")
    
    async def _add_to_existing_position(
        self,
        stock_code: str,
        add_price: int,
        add_quantity: int,
        order_id: str = "",
        strategy_key: Optional[str] = None,
    ) -> Optional[Position]:
        """같은 전략의 활성 포지션에 추가매수 반영."""
        for db in get_db():
            session: Session = db
            query = session.query(Position).filter(
                Position.stock_code == stock_code,
                Position.status == "HOLDING",
                Position.account_mode == get_account_mode(),
            )
            if strategy_key == "jongga":
                today = as_kst().date()
                today_start = datetime.combine(
                    today,
                    datetime.min.time(),
                    tzinfo=KST,
                ).astimezone(timezone.utc).replace(tzinfo=None)
                query = query.filter(
                    Position.strategy_key == "jongga",
                    Position.buy_time >= today_start,
                )
            elif strategy_key:
                query = query.filter(Position.strategy_key == strategy_key)
            position = query.order_by(Position.buy_time.desc()).first()
            if not position:
                return None
            old_qty = position.buy_quantity
            old_amt = position.buy_amount or (position.buy_price * old_qty)
            new_qty = old_qty + add_quantity
            new_amt = old_amt + add_price * add_quantity
            position.buy_quantity = new_qty
            position.buy_price = new_amt // new_qty if new_qty else position.buy_price
            position.buy_amount = new_amt
            if order_id:
                position.buy_order_id = order_id
            session.commit()
            logger.info(
                f"💰 [BUY_EXECUTOR] 추가매수 주문 반영 — {position.stock_name}: "
                f"+{add_quantity}주 @ {add_price:,}원 (키움 API 동기화 대기)"
            )
            asyncio.create_task(self._after_add_buy_followup(position.id, stock_code))
            return position
        return None

    async def _after_add_buy_followup(self, position_id: int, stock_code: str):
        """추가매수 후 키움 평균단가 동기화 → 트레일링 바닥(평균단가×시작%) 상향."""
        await self._update_position_with_actual_price(position_id, stock_code, 5)
        await self.stop_loss_manager.refresh_trailing_floor_for_position(position_id)

    async def _record_buy_fill(
        self,
        position: Position,
        signal: PendingBuySignal,
        price: int,
        quantity: int,
        order_id: str,
        is_add: bool,
        meta: Dict,
    ) -> None:
        """매수 체결 이력 저장 (검증 페이지 타임라인용)."""
        from utils.buy_condition_checks import build_buy_condition_checklist_at_buy
        from utils.position_buy_fills import record_buy_fill
        from utils.trade_verification import _settings_dict

        try:
            settings = self.auto_trade_settings
            sizing = (settings.sizing_method or "FIXED") if settings else "FIXED"
            change_rate = meta.get("change_rate")
            if change_rate is not None:
                change_rate = float(change_rate)
            planned = None
            if settings:
                planned = compute_buy_amount(settings, change_rate, is_add)

            note = None
            strategy = str(meta.get("strategy") or "")
            try:
                entry_leg = int(
                    meta.get("entry_leg")
                    or meta.get("jongga_entry_leg")
                    or meta.get("ymgp_entry_leg")
                    or meta.get("ma1592_entry_leg")
                    or (2 if is_add else 1)
                )
            except (TypeError, ValueError):
                entry_leg = 2 if is_add else 1
            if strategy == "jongga":
                note = f"종가배팅 {entry_leg}차"
            elif strategy == "ymgp":
                note = f"역매공파 {entry_leg}차"
            elif strategy == "ma1592":
                note = f"15/92홀드 {entry_leg}차"
            elif strategy == "rwm_bowl":
                m_type = str(meta.get("m_type") or "")
                note = f"RWM밥그릇 {'M1' if m_type == 'M1_GC' else 'M2'} · 3분봉 눌림"
            elif strategy == "rsi_ladder":
                note = "매수사다리 수동 추가" if meta.get("ladder_extra") else f"매수사다리 {entry_leg}차"
            elif is_add:
                trig = settings.add_buy_trigger if settings else None
                if change_rate is not None and trig is not None:
                    note = f"보유 수익률 {change_rate:.2f}% (추가매수 트리거 +{trig}%)"
                else:
                    note = "피라미딩 추가매수"

            fill_amount = price * quantity
            condition_checks = await build_buy_condition_checklist_at_buy(
                self.kiwoom_api,
                _settings_dict(settings),
                signal,
                meta,
                price,
                change_rate,
                is_add,
                fill_amount,
            )

            for db in get_db():
                session: Session = db
                record_buy_fill(
                    session,
                    position_id=position.id,
                    stock_code=position.stock_code,
                    stock_name=position.stock_name,
                    fill_type="ADD" if is_add else "INITIAL",
                    price=price,
                    quantity=quantity,
                    order_quantity=quantity,
                    signal_id=signal.id,
                    order_id=order_id,
                    planned_amount=planned,
                    change_rate=change_rate,
                    sizing_method=sizing,
                    note=note,
                    condition_checks=condition_checks,
                )
                pos_row = session.query(Position).filter(Position.id == position.id).first()
                if pos_row:
                    cur_ord = int(getattr(pos_row, "order_quantity", None) or 0)
                    # 추가매수 시 주문수량 누적 (기존은 INITIAL만 세팅되어 누락됨)
                    pos_row.order_quantity = cur_ord + quantity if is_add and cur_ord > 0 else max(cur_ord, quantity)
                session.commit()
                logger.info(f"💰 [BUY_EXECUTOR] 매수 체결 이력 저장 — {position.stock_name} {'ADD' if is_add else 'INITIAL'}")
                if strategy == "ma1592":
                    try:
                        from utils.ma1592 import get_universe_store
                        from utils.datetime_kst import now_kst
                        fields = {"entry_leg": max(1, int(entry_leg))}
                        planned = int(meta.get("planned_qty") or 0)
                        if planned > 0:
                            fields["planned_qty"] = planned
                        if entry_leg >= 2:
                            fields["leg2_at"] = now_kst().isoformat(timespec="seconds")
                        store = get_universe_store()
                        if store.get(position.stock_code):
                            store.set_state(position.stock_code, "MANAGE_FULL", **fields)
                    except Exception as e:
                        logger.debug(f"💰 [BUY_EXECUTOR] MA1592 장부 entry_leg 갱신 실패: {e}")
                break
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 매수 체결 이력 저장 오류: {e}")

    async def _update_signal_status(self, signal_id: int, status: str, reason: str = "", order_id: str = ""):
        """신호 상태 업데이트 (실패 사유 포함)"""
        notify_slot: Optional[dict] = None
        try:
            for db in get_db():
                session: Session = db
                signal = session.query(PendingBuySignal).filter(PendingBuySignal.id == signal_id).first()
                if signal:
                    signal.status = status
                    if reason and status == "FAILED":
                        signal.failure_reason = reason[:255]
                    if order_id:
                        # 주문 ID 저장 (필드가 있다면)
                        pass
                    if status == "FAILED" and reason:
                        from notifications.trade_alert import is_buy_slot_capacity_reason
                        if is_buy_slot_capacity_reason(reason):
                            meta = parse_signal_meta(signal)
                            notify_slot = {
                                "stock_name": signal.stock_name or "",
                                "stock_code": signal.stock_code or "",
                                "reason": reason,
                                "strategy": meta.get("strategy") or meta.get("source"),
                            }
                    session.commit()
                    if status == "FAILED":
                        try:
                            meta = parse_signal_meta(signal)
                            if (
                                str(meta.get("strategy") or "") == "ma1592"
                                and not meta.get("is_add_buy")
                            ):
                                from utils.ma1592 import release_stale_wait_hold
                                if release_stale_wait_hold(
                                    signal.stock_code, session=session,
                                ):
                                    logger.info(
                                        f"💰 [BUY_EXECUTOR] MA1592 1차 실패 → "
                                        f"재관찰 {signal.stock_name}({signal.stock_code})"
                                    )
                        except Exception as e:
                            logger.debug(f"💰 [BUY_EXECUTOR] WAIT_HOLD 해제 스킵: {e}")
                    if reason:
                        logger.info(f"💰 [BUY_EXECUTOR] 신호 상태 변경: ID {signal_id} -> {status}, reason={reason}")
                    else:
                        logger.info(f"💰 [BUY_EXECUTOR] 신호 상태 변경: ID {signal_id} -> {status}")

                    # 장부편입 구독 해제: 더 이상 모니터링이 필요없는 최종 상태
                    # FILLED/ORDERED는 HOLDING 포지션으로 이어지므로 구독 유지
                    _TERMINAL_UNSUBSCRIBE_STATUSES = {"FAILED", "EXPIRED", "CANCELLED"}
                    if status in _TERMINAL_UNSUBSCRIBE_STATUSES and signal and signal.stock_code:
                        stock_code = str(signal.stock_code).strip().lstrip("A")
                        # HOLDING 포지션이 있으면 구독 유지
                        from core.models import Position  # noqa: PLC0415
                        has_holding = session.query(Position).filter(
                            Position.stock_code == stock_code,
                            Position.status == "HOLDING",
                        ).first() is not None
                        if not has_holding:
                            try:
                                from managers.realtime_candle_manager import realtime_candle_manager  # noqa: PLC0415
                                if realtime_candle_manager.is_subscribed(stock_code):
                                    asyncio.create_task(realtime_candle_manager.unsubscribe(stock_code))
                                    logger.info(
                                        f"📡 [REALTIME_CANDLE] 장부편입 {status} → 구독 해제: {stock_code}"
                                    )
                            except Exception as _ue:
                                logger.warning(f"📡 [REALTIME_CANDLE] 구독 해제 실패: {_ue}")
                break
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 신호 상태 업데이트 오류: {e}")
            return
        if notify_slot:
            try:
                asyncio.create_task(notify_buy_slot_blocked_async(**notify_slot))
            except Exception as e:
                logger.warning(f"💰 [BUY_EXECUTOR] 슬롯 부족 알림 예약 실패: {e}")
