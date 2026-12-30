"""매수 실행기 — 주문 전 게이트·매수조건 검증·계좌/종목 상태 조회."""
import logging
from datetime import datetime, timezone
from typing import Dict, Optional
from sqlalchemy.orm import Session
from api.kiwoom_api import KiwoomAPI
from core.models import PendingBuySignal, get_db, Position, SellOrder
from core.config import Config
from utils.auto_trade_engine import (
    cap_buy_amount_by_cash,
    cash_reserve_pct,
    check_daily_limits,
    check_entry_gate,
    compute_buy_amount,
    compute_investable_cash,
    effective_min_change_rate,
    evaluate_gate_pack,
    allows_strategy_new_buy,
    is_max_concurrent_positions_reached,
    max_concurrent_positions_limit,
    parse_signal_meta,
    buy_price_skip_reason,
    passes_buy_price_conditions,
)
from utils.auto_trade_activity_log import log_activity
from utils.datetime_kst import KST, as_kst, utc_now_naive

logger = logging.getLogger(__name__)


class BuyValidationMixin:
    """주문 전 검증 (BuyOrderExecutor 믹스인)."""

    async def _evaluate_pre_order_gate(
        self,
        signal: PendingBuySignal,
        meta: Dict,
        current_price: int,
    ) -> Optional[str]:
        """전략별 시간/슬롯/게이트 재검증을 수행해 실패 이유를 반환한다."""
        is_add_buy = bool(meta.get("is_add_buy"))
        strategy = meta.get("strategy")
        strategy_key = strategy or "legacy"
        label = {
            "legacy": "레거시",
            "sangtta": "상따",
            "breakout": "돌파",
            "ymgp": "역매공파",
            "jongga": "종가배팅",
            "fractal": "프랙탈",
            "ma1592": "15/92홀드",
            "rwm_bowl": "RWM밥그릇",
            "rsi_ladder": "매수사다리",
        }.get(strategy_key, strategy_key)

        if not is_add_buy:
            from utils.market_risk_gate import check_market_risk_buy_allowed
            risk_ok, risk_reason = True, ""
            for db in get_db():
                risk_ok, risk_reason = check_market_risk_buy_allowed(
                    self.auto_trade_settings,
                    strategy,
                    session=db,
                    stock_code=signal.stock_code,
                )
                break
            if not risk_ok:
                return risk_reason

        if not is_add_buy:
            allowed, reason = allows_strategy_new_buy(
                self.auto_trade_settings, strategy_key,
            )
            if not allowed:
                return reason or f"{label} 시간 외"

        if strategy_key == "legacy" and not is_add_buy:
            from utils.auto_trade_engine import (
                _count_strategy_slots,
                effective_legacy_max_slots,
                is_strategy_slot_available,
            )
            for db in get_db():
                if not is_strategy_slot_available(
                    self.auto_trade_settings, db, "legacy", for_new_signal=False,
                ):
                    used = _count_strategy_slots(db, "legacy")
                    lim = effective_legacy_max_slots(self.auto_trade_settings)
                    return f"레거시 슬롯 포화 ({used}/{lim})"
                break

        if strategy == "ymgp" and not is_add_buy:
            return "역매공파 전략 폐기"

        from utils.auto_trade_engine import _normalize_strategy_key
        slot_strategy = _normalize_strategy_key(strategy_key)
        if slot_strategy in ("sangtta", "breakout", "jongga", "fractal", "ma1592", "rwm_bowl") and not is_add_buy:
            from utils.auto_trade_engine import (
                is_strategy_slot_available,
                _count_strategy_slots,
                effective_sangtta_max_slots,
                effective_breakout_max_slots,
                effective_jongga_max_slots,
                effective_fractal_max_slots,
                effective_ma1592_max_slots,
                effective_rwm_max_slots,
            )
            for db in get_db():
                if not is_strategy_slot_available(
                    self.auto_trade_settings, db, slot_strategy, for_new_signal=False,
                ):
                    used = _count_strategy_slots(db, slot_strategy)
                    lim = {
                        "sangtta": effective_sangtta_max_slots,
                        "breakout": effective_breakout_max_slots,
                        "jongga": effective_jongga_max_slots,
                        "fractal": effective_fractal_max_slots,
                        "ma1592": effective_ma1592_max_slots,
                        "rwm_bowl": effective_rwm_max_slots,
                    }[slot_strategy](self.auto_trade_settings)
                    return f"{label} 슬롯 포화 ({used}/{lim})"
                break

            if strategy not in ("ma1592", "rwm_bowl"):
                pack = {
                    "sangtta": "sangtta_breakout",
                    "breakout": "oversold_breakout",
                    "jongga": "jongga_closing",
                    "fractal": "ema_fractal_pullback",
                }[strategy]
                if strategy == "sangtta":
                    _prev_close = int(meta.get("prev_close") or 0)
                    if _prev_close > 0 and current_price > 0:
                        _live_cr = round((current_price - _prev_close) / _prev_close * 100, 2)
                    else:
                        _live_cr = meta.get("change_rate")
                    _gate_change_rate = _live_cr
                else:
                    _gate_change_rate = meta.get("change_rate")
                gate_ok, gate_reason = await evaluate_gate_pack(
                    self.kiwoom_api,
                    self.auto_trade_settings,
                    pack,
                    signal.stock_code,
                    current_price,
                    change_rate=_gate_change_rate,
                    ctx=meta,
                    skip_time_check=True,
                )
                if not gate_ok:
                    reason = f"{label} 게이트: {gate_reason}"
                    if any(k in (gate_reason or "") for k in ("유예", "진입 확인 대기", "HOLD 대기", "프랙탈 대기")):
                        return reason
                    return reason
        elif (
            self.auto_trade_settings
            and not is_add_buy
            and strategy_key != "rsi_ladder"
            and self.auto_trade_settings.use_entry_gate
        ):
            gate_ok, gate_reason = await check_entry_gate(
                self.kiwoom_api,
                self.auto_trade_settings,
                signal.stock_code,
                current_price,
            )
            if not gate_ok:
                return f"진입 게이트: {gate_reason}"
        return None
    
    async def _validate_buy_conditions(self, signal: PendingBuySignal) -> Dict:
        """매수 전 검증"""
        try:
            meta = parse_signal_meta(signal)
            is_add_buy = bool(meta.get("is_add_buy"))
            strategy = meta.get("strategy")
            now = as_kst()

            # 1. 시장 시간 — 전략별 전용 윈도우 (레거시 포함)
            strategy_key = strategy or "legacy"
            allowed, reason = allows_strategy_new_buy(
                self.auto_trade_settings, strategy_key, now,
                is_add_buy=is_add_buy,
            )
            if not allowed:
                return {"valid": False, "reason": reason or f"{strategy_key} 시간대 외"}

            # 1b. 일일 손익 한도
            if self.auto_trade_settings:
                halt = check_daily_limits(self.auto_trade_settings)
                if halt:
                    return {"valid": False, "reason": halt}
            
            # 2. 계좌 잔고 확인
            account_info = await self._get_account_info()
            if not account_info:
                return {
                    "valid": False,
                    "reason": "계좌 정보 조회 실패",
                    "retryable": True,
                }

            if strategy == "jongga" and not is_add_buy and "raw" in account_info:
                position_ok, position_reason = self._validate_jongga_new_session(
                    signal.stock_code,
                    account_info.get("raw"),
                )
                if not position_ok:
                    return {"valid": False, "reason": position_reason}

            # meta / is_add_buy already parsed above
            # 1c. 최대 동시 보유 (신규 매수만 — 대기 신호 슬롯 포함)
            # 종가배팅은 jongga_max_slots로 별도 관리 — 전역 한도와 분리
            from utils.auto_trade_engine import _normalize_strategy_key
            # 매수사다리는 사용자가 종목·예산을 직접 지정한 사다리 — 전역 동시보유 한도와 분리
            skip_global_slot_cap = _normalize_strategy_key(strategy_key) in ("jongga", "rsi_ladder")
            if self.auto_trade_settings and not is_add_buy and not skip_global_slot_cap:
                limit = max_concurrent_positions_limit(self.auto_trade_settings)
                if limit > 0:
                    for db in get_db():
                        session: Session = db
                        from utils.auto_trade_engine import (
                            count_open_position_slots,
                            prune_stale_buy_slot_reservations,
                        )
                        if prune_stale_buy_slot_reservations(session):
                            session.commit()
                        if is_max_concurrent_positions_reached(
                            self.auto_trade_settings, session, for_new_signal=False,
                        ):
                            slots = count_open_position_slots(session)
                            return {
                                "valid": False,
                                "reason": (
                                    f"최대 동시 보유 {limit}종목 초과 "
                                    f"(슬롯 {slots}: 보유+대기 신호)"
                                ),
                            }
                        break

            investable = account_info.get("investable_cash", 0)
            deposit = account_info.get("deposit", 0)
            reserve = account_info.get("cash_reserve", 0)
            pct = cash_reserve_pct(self.auto_trade_settings) if self.auto_trade_settings else 10.0
            reserved = 0
            if strategy_key != "rsi_ladder" or not is_add_buy:
                from utils.ladder_cash import load_reserved_add_cash

                reserved = load_reserved_add_cash(
                    exclude_code=signal.stock_code if strategy_key == "rsi_ladder" else None,
                )
                if reserved:
                    investable = max(0, int(investable) - int(reserved))

            if investable <= 0:
                extra = f", 사다리 예약 {reserved:,}원" if reserved else ""
                return {
                    "valid": False,
                    "reason": (
                        f"현금 보유 {pct:.0f}% 유지 — 매수 가능 0원 "
                        f"(예수금 {deposit:,}원, 보유 {reserve:,}원{extra})"
                    ),
                }

            if self.auto_trade_settings:
                planned = compute_buy_amount(
                    self.auto_trade_settings,
                    meta.get("change_rate"),
                    is_add_buy,
                    deposit=deposit,
                )
                if not is_add_buy and strategy == "breakout":
                    from utils.auto_trade_engine import effective_breakout_buy_amount
                    planned = effective_breakout_buy_amount(self.auto_trade_settings, deposit=deposit)
                elif not is_add_buy and strategy == "sangtta":
                    from utils.auto_trade_engine import effective_sangtta_buy_amount
                    planned = effective_sangtta_buy_amount(self.auto_trade_settings, deposit=deposit)
                elif not is_add_buy and strategy == "jongga":
                    from utils.auto_trade_engine import effective_jongga_buy_amount
                    planned = effective_jongga_buy_amount(
                        self.auto_trade_settings,
                        deposit=deposit,
                        entry_leg=int(meta.get("entry_leg") or meta.get("jongga_entry_leg") or 1),
                    )
                elif not is_add_buy and strategy == "fractal":
                    from utils.ema_fractal import risk_qty
                    current_price = await self._get_current_price(signal.stock_code)
                    if not current_price:
                        return {
                            "valid": False,
                            "reason": "현재가 조회 실패(프랙탈 위험수량 계산)",
                            "retryable": True,
                        }
                    stop_px = int(meta.get("stop_price") or 0)
                    entry_px = int(current_price or 0)
                    if stop_px > 0 and entry_px > 0 and stop_px >= entry_px:
                        return {
                            "valid": False,
                            "reason": (
                                f"프랙탈 손절가({stop_px:,}원) ≥ 현재가({entry_px:,}원) — "
                                f"현재가가 손절선 아래로 하락, 매수 취소"
                            ),
                        }
                    risk_pct = float(getattr(self.auto_trade_settings, "fractal_risk_pct", None) or 0.5)
                    cap = int(getattr(self.auto_trade_settings, "fractal_qty_cap", None) or 0)
                    qty = risk_qty(deposit, risk_pct, entry_px, stop_px, qty_cap=cap)
                    planned = qty * entry_px if qty > 0 and entry_px > 0 else 0
                elif not is_add_buy and strategy == "ma1592":
                    # H8: suggested_qty 우선
                    suggested = int(meta.get("suggested_qty") or 0)
                    current_price = await self._get_current_price(signal.stock_code)
                    entry_px = int(current_price or meta.get("current_price") or 0)
                    if suggested > 0 and entry_px > 0:
                        planned = suggested * entry_px
                    else:
                        from utils.ma1592 import params_from_settings, size_position
                        p = params_from_settings(self.auto_trade_settings)
                        stop_px = int(meta.get("stop_price") or meta.get("suggested_stop") or 0)
                        ma15 = float(meta.get("ma15") or 0)
                        if entry_px <= 0:
                            return {
                                "valid": False,
                                "reason": "현재가 조회 실패(MA1592 수량)",
                                "retryable": True,
                            }
                        sizing = size_position(
                            deposit,
                            entry_px,
                            ma15 or entry_px * 0.996,
                            risk_per_trade_pct=float(p["risk_per_trade_pct"]),
                            stop_pct=float(p["stop_pct"]),
                            hard_break_pct=float(p["hard_break_pct"]),
                            max_invest_amount=int(
                                getattr(self.auto_trade_settings, "ma1592_max_invest_amount", None) or 0
                            ),
                            tp1_frac=float(p["tp1_frac"]),
                        )
                        qty = int(sizing.get("qty") or 0)
                        planned = qty * entry_px if qty > 0 else 0
                elif not is_add_buy and strategy == "rwm_bowl":
                    from utils.rwm_bowl import params_from_settings as rwm_params, size_position as rwm_size
                    current_price = await self._get_current_price(signal.stock_code)
                    entry_px = int(current_price or meta.get("current_price") or 0)
                    if entry_px <= 0:
                        return {
                            "valid": False,
                            "reason": "현재가 조회 실패(RWM 수량)",
                            "retryable": True,
                        }
                    cap_px = int(meta.get("entry_cap") or 0)
                    if cap_px > 0 and entry_px > cap_px:
                        return {
                            "valid": False,
                            "reason": f"RWM 매수 상한 초과 ({entry_px:,} > {cap_px:,}) ENTRY_ABOVE_CAP",
                        }
                    stop_px = int(meta.get("stop_price") or 0)
                    if stop_px > 0 and entry_px <= stop_px:
                        return {
                            "valid": False,
                            "reason": f"RWM 하드 손절가({stop_px:,}원) 이하 — 매수 취소",
                        }
                    raw_acct = account_info.get("raw") or {}
                    try:
                        equity = int(float(str(raw_acct.get("prsm_dpst_aset_amt") or 0).replace(",", "")))
                    except (TypeError, ValueError):
                        equity = 0
                    if equity <= 0:
                        equity = deposit
                    p = rwm_params(self.auto_trade_settings)
                    sizing = rwm_size(
                        equity, entry_px, stop_px, p,
                        max_invest_amount=int(
                            getattr(self.auto_trade_settings, "rwm_max_invest_amount", None) or 0
                        ),
                    )
                    qty = int(sizing.get("qty") or 0)
                    meta["suggested_qty"] = qty
                    planned = qty * entry_px if qty > 0 else 0
                elif strategy == "rsi_ladder":
                    suggested = int(meta.get("suggested_qty") or 0)
                    current_price = await self._get_current_price(signal.stock_code)
                    entry_px = int(current_price or meta.get("current_price") or 0)
                    if entry_px <= 0:
                        return {
                            "valid": False,
                            "reason": "현재가 조회 실패(매수사다리 수량)",
                            "retryable": True,
                        }
                    planned = suggested * entry_px if suggested > 0 else 0
                elif is_add_buy and strategy == "ma1592":
                    suggested = int(meta.get("suggested_qty") or 0)
                    current_price = await self._get_current_price(signal.stock_code)
                    entry_px = int(current_price or meta.get("current_price") or 0)
                    if suggested > 0 and entry_px > 0:
                        planned = suggested * entry_px
                    else:
                        from utils.ma1592 import params_from_settings, scale_leg_qty
                        p = params_from_settings(self.auto_trade_settings)
                        planned_qty = int(meta.get("planned_qty") or 0)
                        leg = int(meta.get("entry_leg") or meta.get("ma1592_entry_leg") or 2)
                        qty = scale_leg_qty(planned_qty, leg, p) if planned_qty > 0 else 0
                        planned = qty * entry_px if qty > 0 and entry_px > 0 else 0
                elif is_add_buy and strategy == "jongga":
                    from utils.auto_trade_engine import effective_jongga_buy_amount
                    planned = effective_jongga_buy_amount(
                        self.auto_trade_settings,
                        deposit=deposit,
                        entry_leg=int(meta.get("entry_leg") or meta.get("jongga_entry_leg") or 2),
                    )
                planned = cap_buy_amount_by_cash(planned, investable)
                if planned <= 0:
                    return {
                        "valid": False,
                        "reason": (
                            f"현금 보유 {pct:.0f}% 적용 후 매수 가능 금액 부족 "
                            f"(가능 {investable:,}원, 예수금 {deposit:,}원)"
                        ),
                    }
            
            # 3. 종목 상태 확인 (상장폐지, 거래정지 등)
            stock_status = await self._check_stock_status(signal.stock_code)
            if not stock_status["tradeable"]:
                return {"valid": False, "reason": f"거래 불가 종목: {stock_status['reason']}"}
            
            # 4. 중복 주문 확인
            if await self._has_pending_order(signal.stock_code, exclude_signal_id=signal.id):
                return {"valid": False, "reason": "이미 대기 중인 주문 존재"}

            # 5. 대시보드 매수 조건 (가격/등락률) — 추가매수는 수익률 트리거로 이미 검증됨
            if is_add_buy:
                # 익일 시초 물타기(open_avg_down)는 전날 매수 포지션이 대상이라 '당일' 제한을 걸면 안 됨
                is_open_avg_down = bool(meta.get("open_avg_down")) or str(
                    meta.get("source") or ""
                ) == "jongga_open_avg_down"
                holding = False
                for db in get_db():
                    query = db.query(Position).filter(
                        Position.stock_code == signal.stock_code,
                        Position.status == "HOLDING",
                    )
                    if strategy == "jongga" and not is_open_avg_down:
                        today = as_kst().date()
                        today_start = datetime.combine(
                            today,
                            datetime.min.time(),
                            tzinfo=KST,
                        ).astimezone(timezone.utc).replace(tzinfo=None)
                        query = query.filter(
                            Position.buy_time >= today_start
                        )
                    holding = query.first() is not None
                    break
                if not holding:
                    reason = (
                        "당일 종가배팅 추가매수 대상 포지션 없음"
                        if strategy == "jongga"
                        else "추가매수 대상 포지션 없음"
                    )
                    return {"valid": False, "reason": reason}

            if self.auto_trade_settings and not is_add_buy:
                cfg = self.auto_trade_settings
                strategy = meta.get("strategy")
                if strategy in ("sangtta", "breakout", "jongga"):
                    current_price = await self._get_current_price(signal.stock_code)
                    if not current_price:
                        return {
                            "valid": False,
                            "reason": "현재가 조회 실패(매수조건 검증)",
                            "retryable": True,
                        }
                    # 상따 전략: 시그널 생성 시점의 등락률이 아닌 현재가 기준으로 재계산
                    # (시그널 생성 후 가격이 급등해 밴드 상단 15%를 초과해도 매수되는 버그 방지)
                    if strategy == "sangtta":
                        _prev_close = int(meta.get("prev_close") or 0)
                        if _prev_close > 0 and current_price > 0:
                            change_rate = round((current_price - _prev_close) / _prev_close * 100, 2)
                        else:
                            # prev_close 미저장 시그널 대비 스냅샷 폴백
                            snap = await self.kiwoom_api.get_stock_snapshot(signal.stock_code)
                            if snap.get("success"):
                                snap_data = snap.get("snapshot") or {}
                                try:
                                    snap_price = int(snap_data.get("current_price") or 0)
                                except (TypeError, ValueError):
                                    snap_price = 0
                                try:
                                    snap_cr = float(str(snap_data.get("change_rate", "0")).replace(",", "").replace("+", ""))
                                except (TypeError, ValueError):
                                    snap_cr = None
                                if snap_cr is not None and snap_price > 0:
                                    change_rate = snap_cr
                                elif snap_cr is not None and abs(snap_cr) > 0:
                                    change_rate = snap_cr
                                else:
                                    change_rate = None
                            else:
                                change_rate = None
                    else:
                        change_rate = meta.get("change_rate")
                        if change_rate is not None:
                            try:
                                change_rate = float(change_rate)
                            except (TypeError, ValueError):
                                change_rate = None
                        if change_rate is None:
                            snap = await self.kiwoom_api.get_stock_snapshot(signal.stock_code)
                            if snap.get("success"):
                                snap_data = snap.get("snapshot") or {}
                                try:
                                    snap_price = int(snap_data.get("current_price") or 0)
                                except (TypeError, ValueError):
                                    snap_price = 0
                                try:
                                    snap_cr = float(str(snap_data.get("change_rate", "0")).replace(",", "").replace("+", ""))
                                except (TypeError, ValueError):
                                    snap_cr = None
                                if snap_cr is not None and snap_price > 0:
                                    change_rate = snap_cr
                                elif snap_cr is not None and abs(snap_cr) > 0:
                                    change_rate = snap_cr
                    if cfg.buy_below_price and current_price > int(cfg.buy_below_price):
                        return {"valid": False, "reason": f"매수가 상한 초과 ({current_price:,} > {int(cfg.buy_below_price):,})"}
                    pack = {
                        "sangtta": "sangtta_breakout",
                        "breakout": "oversold_breakout",
                        "jongga": "jongga_closing",
                    }[strategy]
                    gate_ok, gate_reason = await evaluate_gate_pack(
                        self.kiwoom_api, cfg,
                        pack,
                        signal.stock_code, current_price,
                        change_rate=change_rate,
                        ctx=meta,
                    )
                    if not gate_ok:
                        label = {
                            "sangtta": "상따",
                            "breakout": "돌파",
                            "ymgp": "역매공파",
                            "jongga": "종가배팅",
                        }[strategy]
                        return {"valid": False, "reason": f"{label} 게이트: {gate_reason}"}
                else:
                    # 프랙탈·MA1592은 자체 게이트만 사용 — 레거시 최소등락률(예: 3.5%) 미적용
                    is_fractal = strategy == "fractal"
                    is_ma1592 = strategy == "ma1592"
                    is_rwm = strategy == "rwm_bowl"
                    # 매수사다리: 사용자가 지정한 종목·사다리 — 레거시 등락률·가격상한·진입 게이트 미적용
                    is_ladder = strategy == "rsi_ladder"
                    skip_legacy_momentum = is_fractal or is_ma1592 or is_rwm or is_ladder
                    need_min_change = (
                        (not skip_legacy_momentum) and effective_min_change_rate(cfg) is not None
                    )
                    need_price_cap = bool(cfg.buy_below_price) and not is_ladder
                    need_price = need_price_cap or need_min_change
                    need_gate = bool(cfg.use_entry_gate) and not (is_ma1592 or is_rwm or is_ladder)
                    if need_price or need_gate:
                        current_price = await self._get_current_price(signal.stock_code)
                        if not current_price:
                            return {"valid": False, "reason": "현재가 조회 실패(매수조건 검증)"}
                        change_rate = None
                        try:
                            if meta.get("change_rate") is not None:
                                change_rate = float(meta.get("change_rate"))
                        except (TypeError, ValueError):
                            change_rate = None
                        if need_price:
                            if need_min_change:
                                snap = await self.kiwoom_api.get_stock_snapshot(signal.stock_code)
                                if snap.get("success"):
                                    snap_data = snap.get("snapshot") or {}
                                    snap_price = 0
                                    snap_cr = None
                                    try:
                                        snap_price = int(snap_data.get("current_price") or 0)
                                    except (TypeError, ValueError):
                                        snap_price = 0
                                    try:
                                        snap_cr = float(str(snap_data.get("change_rate", "0")).replace(",", "").replace("+", ""))
                                    except (TypeError, ValueError):
                                        snap_cr = None
                                    # 스냅샷이 유효(현재가>0)하면 최신 등락 사용, 아니면 신호 메타 유지
                                    # (ka10006 flat 미파싱 시 price=0/rate=0 오판 방어)
                                    if snap_price > 0 and snap_cr is not None:
                                        change_rate = snap_cr
                                    elif change_rate is None and snap_cr is not None:
                                        change_rate = snap_cr
                                if not passes_buy_price_conditions(cfg, current_price, change_rate):
                                    skip = buy_price_skip_reason(cfg, current_price, change_rate) or "매수 조건 미충족(가격/등락률)"
                                    return {"valid": False, "reason": skip}
                            elif need_price_cap and current_price > int(cfg.buy_below_price):
                                return {
                                    "valid": False,
                                    "reason": (
                                        f"매수가 상한 초과 "
                                        f"({current_price:,} > {int(cfg.buy_below_price):,})"
                                    ),
                                }

                        if need_gate:
                            gate_ok, gate_reason = await check_entry_gate(
                                self.kiwoom_api, cfg, signal.stock_code, current_price,
                                skip_volume_ratio=is_fractal,
                                skip_day_position=is_fractal,
                            )
                            if not gate_ok:
                                return {"valid": False, "reason": f"진입 게이트: {gate_reason}"}

            return {"valid": True, "reason": "검증 통과"}
            
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 매수 조건 검증 오류: {e}")
            return {"valid": False, "reason": f"검증 오류: {e}"}

    def _validate_jongga_new_session(
        self,
        stock_code: str,
        balance: Optional[Dict],
    ) -> tuple[bool, str]:
        """신규 종가배팅은 실제 기존 잔고와 유령 포지션을 먼저 판정한다."""
        code = KiwoomAPI.normalize_stock_code(stock_code)
        holdings = (balance or {}).get("stk_acnt_evlt_prst")
        if not isinstance(holdings, list):
            return False, "종가배팅 매수 보류: 계좌 보유종목 확인 실패"

        actual_qty = 0
        for holding in holdings:
            if KiwoomAPI.normalize_stock_code(holding.get("stk_cd", "")) != code:
                continue
            try:
                actual_qty = int(str(holding.get("qty") or 0).replace(",", ""))
            except (TypeError, ValueError):
                actual_qty = 0
            break

        for db in get_db():
            rows = db.query(Position).filter(
                Position.stock_code == code,
                Position.status == "HOLDING",
            ).all()
            if actual_qty <= 0:
                cleaned = 0
                for position in rows:
                    pending = db.query(SellOrder).filter(
                        SellOrder.position_id == position.id,
                        SellOrder.status.in_(("PENDING", "ORDERED")),
                    ).first()
                    if pending:
                        return False, (
                            f"종가배팅 매수 보류: {position.stock_name} 기존 매도 주문 진행 중 "
                            f"(position_id={position.id})"
                        )
                    position.status = "MANUAL_SELL"
                    position.sell_time = utc_now_naive()
                    cleaned += 1
                if cleaned:
                    db.commit()
                    log_activity(
                        "SELL",
                        f"유령 포지션 자동 정리 후 신규 매수 허용: {code} {cleaned}건",
                        "warn",
                        stock_code=code,
                        strategy="jongga",
                    )
                return True, "검증 통과"

            if rows:
                details = ", ".join(
                    f"{p.strategy_key or 'legacy'} #{p.id} {int(p.buy_quantity or 0)}주"
                    for p in rows
                )
                return False, (
                    f"종가배팅 매수 차단: 기존 실제 잔고 {actual_qty}주 존재 "
                    f"({details})"
                )

            return False, (
                f"종가배팅 매수 차단: DB 포지션 없는 계좌 잔고 {actual_qty}주 존재 "
                "(수동 확인 필요)"
            )
        return False, "종가배팅 매수 보류: 포지션 확인 실패"
    
    async def _get_account_info(self) -> Optional[Dict]:
        """계좌 정보 조회 — API _error/빈응답은 None (예수금 0원으로 위장하지 않음)."""
        account_number = (
            Config.KIWOOM_MOCK_ACCOUNT_NUMBER
            if Config.KIWOOM_USE_MOCK_ACCOUNT
            else Config.KIWOOM_ACCOUNT_NUMBER
        )
        if not account_number:
            logger.error(
                "💰 [BUY_EXECUTOR] 계좌번호가 설정되지 않았습니다 "
                "(KIWOOM_ACCOUNT_NUMBER / KIWOOM_MOCK_ACCOUNT_NUMBER)"
            )
            return None

        def _to_int(v) -> int:
            try:
                if v is None:
                    return 0
                if isinstance(v, (int, float)):
                    return int(v)
                s = str(v).strip().replace(",", "")
                if s.startswith("+"):
                    s = s[1:]
                if s == "":
                    return 0
                return int(float(s))
            except Exception:
                return 0

        try:
            from utils.api_traffic_guard import APIPriority

            # 매수 검증용 잔고는 HIGH — 스캐너/관측 LOW·차트에 밀려 rate_limit 나지 않게
            raw = await self.kiwoom_api.get_account_balance(
                account_number,
                priority=APIPriority.HIGH,
                max_wait=25.0,
            )
            if not raw:
                logger.warning("💰 [BUY_EXECUTOR] 잔고 조회 빈 응답")
                return None
            if raw.get("_error"):
                err = raw.get("_error_msg") or raw.get("_error")
                logger.warning(f"💰 [BUY_EXECUTOR] 잔고 조회 실패: {err}")
                return None

            entr = _to_int(raw.get("entr") or 0)
            d2 = _to_int(raw.get("d2_entra") or 0)
            investable, reserve = compute_investable_cash(entr, self.auto_trade_settings)
            if d2 <= 0:
                investable = 0
            else:
                investable = min(investable, d2)
            return {
                "deposit": entr,
                "d2_entra": d2,
                "available_cash": entr,
                "investable_cash": investable,
                "cash_reserve": reserve,
                "raw": raw,
            }
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 계좌 정보 조회 오류: {e}")
            return None

    async def _check_stock_status(self, stock_code: str) -> Dict:
        """종목 상태 확인"""
        try:
            # 기존 구현은 get_stock_info()를 호출했는데 KiwoomAPI에 해당 메서드가 없어 항상 실패했음.
            # 최소 검증으로 현재가 조회 성공 여부로 거래 가능 여부를 판단한다.
            current_price = await self.kiwoom_api.get_current_price(
                stock_code, allow_off_hours=True,
            )
            if not current_price or current_price <= 0:
                return {"tradeable": False, "reason": "현재가 조회 실패/0원"}
            return {"tradeable": True, "reason": "정상(현재가 조회 성공)"}
            
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 종목 상태 확인 오류: {e}")
            # 상태 확인 자체 오류는 거래불가로 만들면 '영원히 매수 안 됨'이 될 수 있어 보수적으로 통과 처리
            return {"tradeable": True, "reason": f"상태 확인 스킵(오류): {e}"}
    
    async def _has_pending_order(self, stock_code: str, exclude_signal_id: Optional[int] = None) -> bool:
        """대기 중인 주문 확인"""
        try:
            for db in get_db():
                session: Session = db
                q = session.query(PendingBuySignal).filter(
                    PendingBuySignal.stock_code == stock_code,
                    PendingBuySignal.status.in_(["PENDING", "ORDERED"])
                )
                if exclude_signal_id is not None:
                    q = q.filter(PendingBuySignal.id != exclude_signal_id)
                pending_order = q.first()
                
                if pending_order:
                    return True
                break
            
            return False
            
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 대기 주문 확인 오류: {e}")
            return False
    
    async def _get_current_price(self, stock_code: str) -> Optional[int]:
        """현재가 조회 — NXT 애프터(15:30~20:00)도 허용."""
        try:
            current_price = await self.kiwoom_api.get_current_price(
                stock_code, allow_off_hours=True,
            )
            return current_price
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 현재가 조회 오류: {e}")
            return None
