"""자동매매 스캐너 — 후보 종목 매수조건 평가·신호 생성과 보유/쿨다운/한도 가드."""
import logging
from datetime import timedelta
from typing import Dict, Tuple
from sqlalchemy.orm import Session
from api.kiwoom_api import KiwoomAPI
from core.models import AutoTradeSettings, PendingBuySignal, Position, get_db
from managers.signal_manager import SignalType, signal_manager
from utils.auto_trade_engine import (
    buy_price_skip_reason,
    check_entry_gate,
    evaluate_gate_pack,
    passes_buy_price_conditions,
)
from utils.auto_trade_activity_log import log_activity
from utils.datetime_kst import kst_day_start_utc_naive, utc_now_naive
from managers.scanner_helpers import AUTO_TRADE_CONDITION_ID

logger = logging.getLogger(__name__)


class ScanEvaluateMixin:
    """후보 평가와 신규 매수 가드 (AutoTradeScanner 믹스인)."""

    async def _evaluate_and_signal(self, settings: AutoTradeSettings, item: Dict) -> Tuple[bool, str]:
        code = KiwoomAPI.normalize_stock_code(item.get("stock_code", ""))
        name = item.get("stock_name") or code
        if not code:
            return False, "no_price"

        # 📡 실시간 구독 가격이 있으면 우선 사용 (REST API snapshot 호출 절감)
        try:
            from managers.realtime_candle_manager import realtime_candle_manager  # noqa: PLC0415
            rt_bar = realtime_candle_manager.get_latest_bar(code)
            if rt_bar and rt_bar.get("close", 0) > 0:
                old_price = item.get("current_price")
                item = dict(item)  # 원본 dict 보호
                item["current_price"] = rt_bar["close"]
                if old_price and old_price != rt_bar["close"]:
                    logger.debug(
                        f"📡 [REALTIME_CANDLE] {name}({code}) "
                        f"현재가 갱신: {old_price:,} → {rt_bar['close']:,} (실시간)"
                    )
        except Exception:
            pass

        if await self._has_open_interest(code):
            src = item.get("source")
            if src in ("sangtta", "breakout", "fractal", "ma1592"):
                self._log_scan_skip(name, code, "보유·대기", "이미 보유/대기", strategy=str(src))
            else:
                logger.debug(f"📈 [AUTO_SCANNER] 이미 보유/대기 — 스킵: {name}")
            return False, "holding"

        if await self._in_cooldown(code, settings.reorder_cooldown_sec or 300):
            src = item.get("source")
            if src in ("sangtta", "breakout", "fractal", "ma1592"):
                self._log_scan_skip(name, code, "쿨다운", "재주문 쿨다운", strategy=str(src))
            return False, "cooldown"

        price = item.get("current_price")
        change_rate = item.get("change_rate")
        if not price or price <= 0:
            snap = await self.kiwoom_api.get_stock_snapshot(code)
            if snap.get("success"):
                s = snap.get("snapshot") or {}
                price = s.get("current_price") or price
                if change_rate is None:
                    try:
                        change_rate = float(str(s.get("change_rate", "0")).replace(",", ""))
                    except (TypeError, ValueError):
                        change_rate = None
            else:
                price = await self.kiwoom_api.get_current_price(code, allow_off_hours=True)
        if not price or price <= 0:
            src = item.get("source")
            if src in ("sangtta", "breakout", "fractal", "ma1592"):
                self._log_scan_skip(name, code, "시세", "현재가 없음", strategy=str(src))
            return False, "no_price"

        # 전략별 시간대 / 슬롯 제약 확인 (예: sangtta 전용 윈도우 및 쿼터)
        strategy = item.get("source", "scanner")
        if strategy == "sangtta":
            strategy = "sangtta"
        elif strategy in ("screener", "condition", "both", "watchlist", "scanner"):
            strategy = "legacy"
        else:
            strategy = str(strategy or "legacy")

        if strategy in ("sangtta", "breakout", "fractal", "ma1592"):
            label = {
                "sangtta": "상따", "breakout": "돌파", "fractal": "프랙탈", "ma1592": "MA1592",
            }.get(strategy, strategy)
            try:
                chg_s = f"{float(change_rate):+.2f}%" if change_rate is not None else "?"
            except (TypeError, ValueError):
                chg_s = "?"
            logger.info(
                f"📈 [AUTO_SCANNER] [{label}] 평가 {name}({code}) "
                f"가격={int(price):,} 등락={chg_s}"
            )

        # 전략 패키지는 전역 signal_min 대신 자체 등락·과열 규칙을 사용
        if strategy not in ("sangtta", "breakout", "fractal", "ma1592"):
            if not passes_buy_price_conditions(settings, price, change_rate):
                skip = buy_price_skip_reason(settings, price, change_rate) or "매수 조건 미충족"
                self._log_scan_skip(name, code, "등락/가격", skip)
                return False, "price_cond"
        elif settings.buy_below_price and price > int(settings.buy_below_price):
            skip = f"매수가 상한 초과 ({price:,} > {int(settings.buy_below_price):,})"
            self._log_scan_skip(name, code, "등락/가격", skip, strategy=strategy)
            return False, "price_cond"

        from utils.market_risk_gate import check_market_risk_buy_allowed
        risk_ok, risk_reason = True, ""
        for db in get_db():
            risk_ok, risk_reason = check_market_risk_buy_allowed(
                settings,
                strategy,
                eval_cache=getattr(self, "_market_risk_eval_cache", None),
                session=db,
                stock_code=code,
            )
            break
        if not risk_ok:
            self._log_scan_skip(
                name, code, "장세", risk_reason,
                strategy=strategy if strategy in ("sangtta", "breakout") else "",
            )
            return False, "market_risk"

        if strategy == "sangtta":
            # 전략별 시간 허용 여부
            from utils.auto_trade_engine import allows_strategy_new_buy, is_strategy_slot_available
            allowed, reason = allows_strategy_new_buy(settings, "sangtta")
            if not allowed:
                self._log_scan_skip(
                    name, code, "게이트", reason or "상따 시간 외", strategy="sangtta",
                )
                return False, "gate"
            # 전략별 슬롯 확인
            for db in get_db():
                if not is_strategy_slot_available(settings, db, "sangtta", for_new_signal=True):
                    from utils.auto_trade_engine import _count_strategy_slots, effective_sangtta_max_slots
                    used = _count_strategy_slots(db, "sangtta")
                    lim = effective_sangtta_max_slots(settings)
                    self._log_scan_skip(
                        name, code, "게이트", f"상따 슬롯 포화 ({used}/{lim})",
                        strategy="sangtta",
                    )
                    return False, "gate"
                break
            gate_ok, gate_reason = await evaluate_gate_pack(
                self.kiwoom_api,
                settings,
                "sangtta_breakout",
                code,
                price,
                change_rate=change_rate,
                skip_time_check=True,
            )
            gate_ctx = {}
        elif strategy == "breakout":
            from utils.auto_trade_engine import allows_strategy_new_buy, is_strategy_slot_available
            allowed, reason = allows_strategy_new_buy(settings, "breakout")
            if not allowed:
                self._log_scan_skip(
                    name, code, "게이트", reason or "돌파 시간 외", strategy="breakout",
                )
                return False, "gate"
            for db in get_db():
                if not is_strategy_slot_available(settings, db, "breakout", for_new_signal=True):
                    from utils.auto_trade_engine import _count_strategy_slots, effective_breakout_max_slots
                    used = _count_strategy_slots(db, "breakout")
                    lim = effective_breakout_max_slots(settings)
                    self._log_scan_skip(
                        name, code, "게이트", f"돌파 슬롯 포화 ({used}/{lim})",
                        strategy="breakout",
                    )
                    return False, "gate"
                break
            gate_ctx = {}
            gate_ok, gate_reason = await evaluate_gate_pack(
                self.kiwoom_api,
                settings,
                "oversold_breakout",
                code,
                price,
                change_rate=change_rate,
                ctx=gate_ctx,
                skip_time_check=True,
                update_soft_streak=True,
            )
        elif strategy == "fractal":
            from utils.auto_trade_engine import allows_strategy_new_buy, is_strategy_slot_available
            allowed, reason = allows_strategy_new_buy(settings, "fractal")
            if not allowed:
                self._log_scan_skip(
                    name, code, "게이트", reason or "프랙탈 시간 외", strategy="fractal",
                )
                return False, "gate"
            for db in get_db():
                if not is_strategy_slot_available(settings, db, "fractal", for_new_signal=True):
                    from utils.auto_trade_engine import _count_strategy_slots, effective_fractal_max_slots
                    used = _count_strategy_slots(db, "fractal")
                    lim = effective_fractal_max_slots(settings)
                    self._log_scan_skip(
                        name, code, "게이트", f"프랙탈 슬롯 포화 ({used}/{lim})",
                        strategy="fractal",
                    )
                    return False, "gate"
                break
            gate_ctx = {
                "stock_name": name,
                "watching_started_at": item.get("detected_at"),
            }
            if item.get("fractal_sticky"):
                sticky_meta = self._fractal_sticky_meta(code)
                if sticky_meta:
                    gate_ctx["watching_started_at"] = sticky_meta.get("detected_at")
            gate_ok, gate_reason = await evaluate_gate_pack(
                self.kiwoom_api,
                settings,
                "ema_fractal_pullback",
                code,
                price,
                change_rate=change_rate,
                ctx=gate_ctx,
                skip_time_check=True,
            )
        elif strategy == "ma1592":
            from utils.auto_trade_engine import allows_strategy_new_buy, is_strategy_slot_available
            allowed, reason = allows_strategy_new_buy(settings, "ma1592")
            if not allowed:
                self._log_scan_skip(
                    name, code, "게이트", reason or "MA1592 시간 외", strategy="ma1592",
                )
                return False, "gate"
            for db in get_db():
                if not is_strategy_slot_available(settings, db, "ma1592", for_new_signal=True):
                    from utils.auto_trade_engine import _count_strategy_slots, effective_ma1592_max_slots
                    used = _count_strategy_slots(db, "ma1592")
                    lim = effective_ma1592_max_slots(settings)
                    self._log_scan_skip(
                        name, code, "게이트", f"MA1592 슬롯 포화 ({used}/{lim})",
                        strategy="ma1592",
                    )
                    return False, "gate"
                break
            gate_ctx = {"stock_name": name, "already_in_position": False}
            gate_ok, gate_reason = await evaluate_gate_pack(
                self.kiwoom_api,
                settings,
                "ma1592_hold",
                code,
                price,
                change_rate=change_rate,
                ctx=gate_ctx,
                skip_time_check=True,
            )
        else:
            from utils.auto_trade_engine import allows_strategy_new_buy, is_strategy_slot_available
            allowed, reason = allows_strategy_new_buy(settings, "legacy")
            if not allowed:
                self._log_scan_skip(
                    name, code, "게이트", reason or "레거시 시간 외", strategy="legacy",
                )
                return False, "gate"
            for db in get_db():
                if not is_strategy_slot_available(settings, db, "legacy", for_new_signal=True):
                    from utils.auto_trade_engine import _count_strategy_slots, effective_legacy_max_slots
                    used = _count_strategy_slots(db, "legacy")
                    lim = effective_legacy_max_slots(settings)
                    self._log_scan_skip(
                        name, code, "게이트", f"레거시 슬롯 포화 ({used}/{lim})",
                        strategy="legacy",
                    )
                    return False, "gate"
                break
            gate_ctx = {}
            gate_ok, gate_reason = await check_entry_gate(self.kiwoom_api, settings, code, price)

        if not gate_ok:
            from utils.auto_trade_engine import (
                classify_breakout_wait_kind,
                is_breakout_watching_reason,
            )
            wait_kind = classify_breakout_wait_kind(gate_reason) if strategy == "breakout" else None
            if strategy == "breakout" and wait_kind and is_breakout_watching_reason(gate_reason):
                watch_meta = {
                    "current_price": price,
                    "change_rate": change_rate,
                    "source": item.get("source", "scanner"),
                    "strategy": "breakout",
                    "gate_pack": "oversold_breakout",
                    "order_ready": False,
                    "wait_kind": wait_kind,
                    "wait_reason": gate_reason,
                    "level_kind": gate_ctx.get("level_kind"),
                    "level_price": gate_ctx.get("level_price"),
                    "breakout_level_price": gate_ctx.get("breakout_level_price")
                    or gate_ctx.get("level_price"),
                    "day_volume": gate_ctx.get("day_volume"),
                    "prev_volume": gate_ctx.get("prev_volume"),
                    "volume_ratio": gate_ctx.get("volume_ratio"),
                    "confirm_close": gate_ctx.get("confirm_close"),
                    "confirm_high": gate_ctx.get("confirm_high"),
                    "entry_soft_streak": gate_ctx.get("entry_soft_streak"),
                    "entry_soft_polls": gate_ctx.get("entry_soft_polls"),
                    "hold_breakout_low": gate_ctx.get("hold_breakout_low"),
                    "ma20": gate_ctx.get("ma20"),
                    "ma20_grace_bars": gate_ctx.get("ma20_grace_bars"),
                    "ma20_grace_slot": gate_ctx.get("ma20_grace_slot"),
                    "ma20_grace_reason": gate_ctx.get("ma20_grace_reason"),
                    "ma20_grace_breakout_level": gate_ctx.get("ma20_grace_breakout_level"),
                    "ma20_grace_inherit_body_ok": gate_ctx.get("ma20_grace_inherit_body_ok"),
                    "ma20_grace_inherit_volume_ok": gate_ctx.get("ma20_grace_inherit_volume_ok"),
                    "ma20_grace_breakout_body_pct": gate_ctx.get("ma20_grace_breakout_body_pct"),
                    "ma20_grace_breakout_day_volume": gate_ctx.get("ma20_grace_breakout_day_volume"),
                    "ma20_grace_breakout_prev_volume": gate_ctx.get("ma20_grace_breakout_prev_volume"),
                }
                wok, wreason = await signal_manager.create_watching_detail(
                    condition_id=AUTO_TRADE_CONDITION_ID,
                    stock_code=code,
                    stock_name=name,
                    signal_type=SignalType.AUTO_TRADE,
                    additional_data=watch_meta,
                )
                if wok:
                    msg = f"관측(WATCHING) [{wait_kind}]: {name}({code}) — {gate_reason}"
                    logger.info(f"📈 [AUTO_SCANNER] {msg}")
                    log_activity("SCANNER", msg, "info", stock_code=code, stock_name=name)
                    return False, "watching"
                self._log_scan_skip(
                    name, code, "관측", f"{gate_reason} · {wreason}", strategy="breakout",
                )
                return False, "gate"
            from utils.ema_fractal import is_fractal_wait_reason, is_fractal_fail_reason
            if strategy == "fractal" and is_fractal_wait_reason(gate_reason):
                watch_meta = {
                    "current_price": price,
                    "change_rate": change_rate,
                    "source": "fractal",
                    "strategy": "fractal",
                    "gate_pack": "ema_fractal_pullback",
                    "order_ready": False,
                    "wait_kind": "fractal_setup",
                    "wait_reason": gate_reason,
                    "fractal_checks": gate_ctx.get("fractal_checks"),
                    "watching_started_at": gate_ctx.get("watching_started_at"),
                }
                wok, wreason = await signal_manager.create_watching_detail(
                    condition_id=AUTO_TRADE_CONDITION_ID,
                    stock_code=code,
                    stock_name=name,
                    signal_type=SignalType.AUTO_TRADE,
                    additional_data=watch_meta,
                )
                if wok:
                    msg = f"관측(WATCHING) [fractal]: {name}({code}) — {gate_reason}"
                    logger.info(f"📈 [AUTO_SCANNER] {msg}")
                    log_activity("SCANNER", msg, "info", stock_code=code, stock_name=name)
                    return False, "watching"
                self._log_scan_skip(
                    name, code, "관측", f"{gate_reason} · {wreason}", strategy="fractal",
                )
                return False, "gate"
            if strategy == "fractal" and is_fractal_fail_reason(gate_reason):
                # 스티키 관측 중 최종 탈락이면 신호 FAILED
                for db in get_db():
                    from utils.auto_trade_engine import parse_signal_meta
                    sig = (
                        db.query(PendingBuySignal)
                        .filter(
                            PendingBuySignal.stock_code == code,
                            PendingBuySignal.status == "WATCHING",
                        )
                        .first()
                    )
                    if sig and parse_signal_meta(sig).get("strategy") == "fractal":
                        sig.status = "FAILED"
                        sig.failure_reason = gate_reason
                        db.commit()
                    break
            if strategy == "ma1592" and str(gate_reason or "").startswith("MA1592 대기"):
                self._log_scan_skip(
                    name, code, "대기", gate_reason, strategy="ma1592",
                )
                return False, "watching"
            self._log_scan_skip(
                name, code, "게이트", gate_reason,
                strategy=strategy if strategy in ("sangtta", "breakout", "fractal", "ma1592") else "",
            )
            return False, "gate"

        ok, signal_reason = await signal_manager.create_signal_detail(
            condition_id=AUTO_TRADE_CONDITION_ID,
            stock_code=code,
            stock_name=name,
            signal_type=SignalType.AUTO_TRADE,
            additional_data={
                "current_price": price,
                "change_rate": change_rate,
                "prev_close": item.get("prev_close"),
                "source": item.get("source", "scanner"),
                "strategy": strategy,
                "gate_pack": (
                    "sangtta_breakout" if strategy == "sangtta"
                    else (
                        "oversold_breakout" if strategy == "breakout"
                        else (
                            "ema_fractal_pullback" if strategy == "fractal"
                            else ("ma1592_hold" if strategy == "ma1592" else "legacy_momentum")
                        )
                    )
                ),
                "stop_price": gate_ctx.get("stop_price"),
                "take_profit_price": gate_ctx.get("take_profit_price"),
                "ema50_at_entry": gate_ctx.get("ema50_at_entry"),
                "fractal_rr": gate_ctx.get("fractal_rr"),
                "fractal_checks": gate_ctx.get("fractal_checks"),
                "prev_high": gate_ctx.get("prev_high"),
                "tp1_price": gate_ctx.get("tp1_price"),
                "tp1_frac": gate_ctx.get("tp1_frac"),
                "suggested_qty": gate_ctx.get("suggested_qty"),
                "qty_tp1": gate_ctx.get("qty_tp1"),
                "planned_qty": gate_ctx.get("planned_qty"),
                "entry_leg": gate_ctx.get("entry_leg") or gate_ctx.get("ma1592_entry_leg"),
                "ma1592_entry_leg": gate_ctx.get("ma1592_entry_leg") or gate_ctx.get("entry_leg"),
                "is_add_buy": bool(gate_ctx.get("is_add_buy")),
                "gc_at": gate_ctx.get("gc_at"),
                "ma15": gate_ctx.get("ma15"),
                "ma92": gate_ctx.get("ma92"),
                "entry_fill": gate_ctx.get("entry_fill"),
                "max_hold_days": gate_ctx.get("max_hold_days"),
                "ma1592_checks": gate_ctx.get("ma1592_checks"),
                "ma1592_scale": gate_ctx.get("ma1592_scale"),
                "reason": gate_ctx.get("reason"),
                "level_kind": gate_ctx.get("level_kind"),
                "level_price": gate_ctx.get("level_price"),
                "breakout_level_price": gate_ctx.get("breakout_level_price") or gate_ctx.get("level_price") or gate_ctx.get("prev_high"),
                "day_volume": gate_ctx.get("day_volume"),
                "prev_volume": gate_ctx.get("prev_volume"),
                "volume_ratio": gate_ctx.get("volume_ratio"),
                "entry_confirm_mode": gate_ctx.get("entry_confirm_mode"),
                "confirm_close": gate_ctx.get("confirm_close"),
                "entry_soft_streak": gate_ctx.get("entry_soft_streak"),
                "entry_soft_polls": gate_ctx.get("entry_soft_polls"),
                "hold_breakout_low": gate_ctx.get("hold_breakout_low"),
                "hold_rsi": gate_ctx.get("hold_rsi"),
                "hold_rsi_prev": gate_ctx.get("hold_rsi_prev"),
                "hold_rsi_cross": gate_ctx.get("hold_rsi_cross"),
            },
        )
        if ok:
            if strategy == "breakout":
                from utils.auto_trade_engine import clear_breakout_entry_state
                clear_breakout_entry_state(code)
            strat_label = {
                "sangtta": "상따",
                "breakout": "돌파",
                "fractal": "프랙탈",
                "ma1592": "MA1592",
            }.get(strategy, "레거시")
            confirm_bit = ""
            if strategy == "breakout" and gate_ctx.get("entry_confirm_mode"):
                confirm_bit = f" 확인={gate_ctx.get('entry_confirm_mode')}"
            msg = (
                f"매수 신호 생성 [{strat_label}]: {name}({code}) "
                f"가격={price:,} 등락={change_rate}%{confirm_bit}"
            )
            logger.info(f"📈 [AUTO_SCANNER] {msg}")
            log_activity("SCANNER", msg, "info", stock_code=code, stock_name=name)
            return True, "signal_ok"
        self._log_scan_skip(
            name, code, "신호", signal_reason,
            strategy=strategy if strategy in ("sangtta", "breakout", "ma1592") else "",
        )
        return False, "signal_fail"

    @staticmethod
    def _log_scan_skip(
        name: str,
        code: str,
        category: str,
        detail: str,
        *,
        strategy: str = "",
    ) -> None:
        label = ""
        if strategy == "sangtta":
            label = "[상따] "
        elif strategy == "breakout":
            label = "[돌파] "
        elif strategy == "jongga":
            label = "[종가배팅] "
        elif strategy == "ma1592":
            label = "[MA1592] "
        elif strategy == "fractal":
            label = "[프랙탈] "
        msg = f"진입 보류 {label}[{category}] {name}({code}): {detail}"
        # 상따/돌파/종가배팅/MA1592은 파일 로그로 추적 (레거시는 대시보드 링버퍼 + debug만 — 노이즈 방지)
        if strategy in ("sangtta", "breakout", "jongga", "ma1592", "fractal"):
            logger.info(f"📈 [AUTO_SCANNER] {msg}")
        else:
            logger.debug(f"📈 [AUTO_SCANNER] {msg}")
        log_activity(
            "SCANNER",
            msg,
            "warn",
            stock_code=code,
            stock_name=name,
            skip_category=category,
            skip_reason=detail,
            strategy=strategy or None,
        )

    async def _has_pending_signal_only(self, stock_code: str) -> bool:
        for db in get_db():
            return self._has_active_pending_signal(db, stock_code)
        return False

    @staticmethod
    def _has_active_pending_signal(session: Session, stock_code: str) -> bool:
        return session.query(PendingBuySignal).filter(
            PendingBuySignal.stock_code == stock_code,
            PendingBuySignal.status.in_(["PENDING", "PROCESSING", "ORDERED"]),
        ).first() is not None

    async def _has_open_interest(self, stock_code: str) -> bool:
        for db in get_db():
            session: Session = db
            holding = session.query(Position).filter(
                Position.stock_code == stock_code,
                Position.status == "HOLDING",
            ).first()
            if holding:
                return True
            if self._has_active_pending_signal(session, stock_code):
                return True
        return False

    async def _in_cooldown(self, stock_code: str, cooldown_sec: int) -> bool:
        """재주문 쿨다운. WATCHING은 관측만이라 쿨다운에 넣지 않음."""
        cutoff = utc_now_naive() - timedelta(seconds=cooldown_sec)
        for db in get_db():
            session: Session = db
            recent = session.query(PendingBuySignal).filter(
                PendingBuySignal.stock_code == stock_code,
                PendingBuySignal.detected_at >= cutoff,
                PendingBuySignal.status != "WATCHING",
            ).first()
            return recent is not None
        return False

    async def _daily_buy_limit_reached(self, settings: AutoTradeSettings) -> bool:
        limit = int(settings.max_daily_buys or 0)
        if limit <= 0:
            return False
        start = kst_day_start_utc_naive()
        count = 0
        for db in get_db():
            session: Session = db
            count = session.query(PendingBuySignal).filter(
                PendingBuySignal.detected_at >= start,
                PendingBuySignal.status.in_(["ORDERED", "PROCESSING", "PENDING"]),
            ).count()
            break
        return count >= limit

    async def _max_positions_reached(self, settings: AutoTradeSettings) -> bool:
        from utils.auto_trade_engine import (
            count_open_position_slots,
            describe_open_position_slots,
            is_max_concurrent_positions_reached,
            prune_stale_buy_slot_reservations,
        )

        for db in get_db():
            session: Session = db
            pruned = prune_stale_buy_slot_reservations(session)
            if pruned:
                session.commit()
                logger.info(f"📈 [AUTO_SCANNER] 만료 매수 신호 {pruned}건 정리")
            if is_max_concurrent_positions_reached(settings, session, for_new_signal=True):
                detail = describe_open_position_slots(session)
                limit = int(settings.max_concurrent_positions or 0)
                logger.debug(
                    f"📈 [AUTO_SCANNER] 동시 보유 슬롯 {detail['total']}/{limit} "
                    f"(보유 {detail['holdings']} + 대기 {detail['reserved']})"
                )
                return True
            break
        return False
