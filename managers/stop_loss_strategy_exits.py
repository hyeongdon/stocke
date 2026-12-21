"""손절 매니저 — 전략별 청산 규칙 (종가배팅·MA1592·RWM·매수사다리·역매공파)."""
import logging
from typing import Optional
from sqlalchemy.orm import Session
from api.kiwoom_api import KiwoomAPI
from core.models import Position, PositionBuyFill, PendingBuySignal, AutoTradeSettings, get_db
from utils.market_hours import is_krx_session
from utils.datetime_kst import as_kst, kst_today, now_kst, utc_now_naive

logger = logging.getLogger(__name__)


class StrategyExitsMixin:
    """전략 전용 청산 판단 (StopLossManager 믹스인)."""

    def _jongga_leg2_filled(self, position_id: int) -> bool:
        from utils.jongga_engine import is_jongga_leg2_fill_note

        try:
            for db in get_db():
                rows = (
                    db.query(PositionBuyFill)
                    .filter(PositionBuyFill.position_id == int(position_id))
                    .all()
                )
                return any(is_jongga_leg2_fill_note(getattr(r, "note", None)) for r in rows)
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] 종가배팅 2차 체결 조회 오류: {e}")
        return False

    async def _eval_jongga_ma_dc_exit(self, position: Position, settings) -> Optional[str]:
        """종가배팅 2차 물타기 후 EMA15≤92 + 이격 확대 시 청산."""
        if not self._jongga_leg2_filled(int(position.id)):
            return None
        from utils.jongga_engine import evaluate_ma_dc_exit_after_avg_down
        from utils.ma1592 import chart_tf_interval_minutes, compute_bar_ma, normalize_chart_tf
        from utils.ema_fractal import drop_forming_minute_bar

        try:
            far_pct = float(getattr(settings, "ma1592_price_lead_far_pct", None) or 1.0)
        except (TypeError, ValueError):
            far_pct = 1.0

        ma15 = 0.0
        ma92 = 0.0
        last_close = None
        exec_tf = normalize_chart_tf("3M")
        interval_min = chart_tf_interval_minutes(exec_tf)
        try:
            raw = await self.kiwoom_api.get_stock_chart_data(
                position.stock_code, exec_tf, max_bars=150, cache_ttl_sec=60,
                allow_off_hours=True,  # NXT 애프터마켓(15:30~20:00) 손절 모니터용
            )
            bars = drop_forming_minute_bar(raw or [], interval_minutes=interval_min)
            closes = []
            for b in bars:
                try:
                    c = float(b.get("close") or 0)
                except (TypeError, ValueError):
                    c = 0
                if c > 0:
                    closes.append(c)
            if closes:
                last_close = closes[-1]
            f, s, _, _ = compute_bar_ma(closes, fast=15, slow=92, ma_type="ema")
            if f is not None:
                ma15 = float(f)
            if s is not None:
                ma92 = float(s)
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] 종가배팅 EMA 조회 실패: {e}")
            return None

        return evaluate_ma_dc_exit_after_avg_down(
            ma15, ma92, close=last_close, avg_down_done=True, far_pct=far_pct,
        )

    def _jongga_open_avg_buy_inflight(self, stock_code: str) -> bool:
        from utils.auto_trade_engine import parse_signal_meta

        try:
            for db in get_db():
                rows = (
                    db.query(PendingBuySignal)
                    .filter(
                        PendingBuySignal.stock_code == stock_code,
                        PendingBuySignal.status.in_(["PENDING", "PROCESSING", "ORDERED"]),
                    )
                    .all()
                )
                for sig in rows:
                    meta = parse_signal_meta(sig)
                    if meta.get("open_avg_down") or meta.get("source") == "jongga_open_avg_down":
                        return True
                    if meta.get("is_add_buy") and str(meta.get("strategy") or "") == "jongga":
                        try:
                            if int(meta.get("entry_leg") or meta.get("jongga_entry_leg") or 0) == 2:
                                return True
                        except (TypeError, ValueError):
                            pass
                return False
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] 시초 물타기 신호 조회 오류: {e}")
        return False

    async def _should_defer_jongga_open_avg_down(
        self,
        position: Position,
        current_price: int,
        sell_reason: str,
        settings: AutoTradeSettings,
    ) -> bool:
        if sell_reason != "STOP_LOSS":
            return False
        from utils.jongga_engine import (
            DEFAULT_STOP_LOSS_PCT,
            at_or_below_stop,
            in_open_avg_down_window,
            is_jongga_open_avg_down_day,
            jongga_pct_stop_price,
            open_avg_down_done_in_state,
            pig_split_enabled,
            prev_session_state,
            should_defer_jongga_stop_for_open_avg_down,
        )

        buy_px = int(getattr(position, "buy_price", None) or 0)
        stored_stop = int(getattr(position, "stop_loss_price", None) or 0)
        sl_pct = getattr(settings, "jongga_stop_loss_pct", None)
        if sl_pct is None:
            sl_pct = DEFAULT_STOP_LOSS_PCT
        calc_stop = jongga_pct_stop_price(buy_px, sl_pct) or 0
        stop_px = stored_stop if stored_stop > 0 else calc_stop
        prev = prev_session_state()
        return should_defer_jongga_stop_for_open_avg_down(
            pig_split=pig_split_enabled(settings),
            first_exit_day=is_jongga_open_avg_down_day(getattr(position, "buy_time", None)),
            in_open_window=in_open_avg_down_window(),
            leg2_filled=self._jongga_leg2_filled(int(position.id)),
            open_avg_already_done=open_avg_down_done_in_state(prev),
            price_at_or_below_stop=at_or_below_stop(current_price, stop_px),
            pending_open_avg_buy=self._jongga_open_avg_buy_inflight(position.stock_code or ""),
        )

    async def _ymgp_daily_bars(self, stock_code: str):
        """역매공파용 일봉 캐시 (프로세스 메모리, 코드당 1회/세션)."""
        if not hasattr(self, "_ymgp_bars_cache"):
            self._ymgp_bars_cache = {}
        code = str(stock_code or "").replace("A", "")
        cached = self._ymgp_bars_cache.get(code)
        if cached is not None:
            return cached
        try:
            bars = await self.kiwoom_api.get_stock_chart_data(code, "1D", max_bars=520)
            self._ymgp_bars_cache[code] = bars or []
            return bars or []
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] ymgp 일봉 조회 실패 {code}: {e}")
            return []

    async def _monitor_ma1592_exit(
        self,
        position: Position,
        current_price: int,
        peak: int,
        buy_price: int,
        profit_loss,
        profit_loss_rate,
        settings,
    ) -> None:
        """MA1592 청산: impulse 분기 전량 청산. 전고 반익절·글로벌 트레일 미사용."""
        from utils.ma1592 import (
            chart_tf_interval_minutes,
            compute_bar_ma,
            evaluate_exit,
            normalize_chart_tf,
            params_from_settings,
            tp1_enabled,
        )
        from utils.ema_fractal import drop_forming_minute_bar
        from utils.sell_reason_labels import classify_exit_reason

        p = params_from_settings(settings)
        # impulse sticky — Position.trailing_armed만 사용 (ymgp_tp_stage 미사용)
        impulse_seen = bool(getattr(position, "trailing_armed", False))
        entry = int(buy_price or 0)
        use_tp1 = tp1_enabled(p)
        tp1_filled = False
        tp1_px = 0
        if use_tp1:
            tp1_px = int(getattr(position, "take_profit_price", None) or 0)
        state = "MANAGE_FULL"

        hold_days = 0
        try:
            bt = getattr(position, "buy_time", None)
            if bt:
                hold_days = max(0, (as_kst().date() - as_kst(bt).date()).days)
        except Exception:
            hold_days = 0

        ma15 = 0.0
        ma92 = 0.0
        bar_open_3m = 0.0
        bar_close_3m = 0.0
        entry_leg = 1
        exec_tf = normalize_chart_tf(p.get("exec_tf") or "3M")
        interval_min = chart_tf_interval_minutes(exec_tf)
        code = KiwoomAPI.normalize_stock_code(position.stock_code or "")
        try:
            from utils.ma1592 import get_universe_store

            row = get_universe_store().get(code)
            if row:
                entry_leg = max(1, int(row.entry_leg or 1))
                if bool(getattr(row, "impulse_seen", False)):
                    impulse_seen = True
        except Exception:
            entry_leg = 1
        try:
            raw = await self.kiwoom_api.get_stock_chart_data(
                position.stock_code, exec_tf, max_bars=150, cache_ttl_sec=60,
                allow_off_hours=True,  # NXT 애프터마켓(15:30~20:00) 3분봉 청산 판단용
            )
            bars = drop_forming_minute_bar(raw or [], interval_minutes=interval_min)
            if bars:
                latest_3m = bars[-1]
                bar_open_3m = float(latest_3m.get("open") or 0)
                bar_close_3m = float(latest_3m.get("close") or 0)
            closes = []
            for b in bars:
                try:
                    c = float(b.get("close") or 0)
                except (TypeError, ValueError):
                    c = 0
                if c > 0:
                    closes.append(c)
            f, s, _, _ = compute_bar_ma(
                closes,
                fast=int(p.get("ma_fast") or 15),
                slow=int(p.get("ma_slow") or 92),
                ma_type=str(p.get("ma_type") or "ema"),
            )
            if f is not None:
                ma15 = float(f)
            if s is not None:
                ma92 = float(s)
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] MA1592 EMA 조회 실패: {e}")

        peak_i = max(int(peak or 0), int(current_price or 0), entry)
        bars_since_peak = 0
        if peak_i > int(current_price or 0):
            bars_since_peak = 1  # 폴링 단위 근사; 정밀은 P2 5분 리플레이

        session_end = False
        if p.get("flatten_eod"):
            kst = as_kst()
            session_end = (kst.hour, kst.minute) >= (15, 20)

        ex = evaluate_exit(
            state=state,
            entry=entry,
            last=float(current_price),
            close=float(current_price),
            open_=float(current_price),
            high=float(current_price),
            ma15=ma15,
            ma92=ma92,
            tp1_price_val=tp1_px,
            tp1_filled=tp1_filled,
            impulse_seen=impulse_seen,
            peak=peak_i,
            bars_since_peak=bars_since_peak,
            hold_days=hold_days,
            session_end=session_end,
            entry_leg=entry_leg,
            params=p,
            bar_open_3m=bar_open_3m,
            bar_close_3m=bar_close_3m,
        )
        await self._update_position_tracking(position.id, peak_i, None)

        if ex and ex.get("impulse_seen") and not impulse_seen:
            await self._persist_ma1592_impulse(position.id, code)

        if not ex:
            return

        reason = str(ex.get("reason") or "STOP_LOSS")
        qty_frac = float(ex.get("qty_frac") or 1.0)
        qty = int(position.buy_quantity or 0)
        sell_n = qty
        # 전고 반익절 비활성(기본): 항상 전량. 레거시 TP1 ON일 때만 부분매도.
        if use_tp1 and qty_frac < 1.0 and qty >= 2:
            sell_n = max(1, int(qty * qty_frac))
            sell_n = min(sell_n, qty - 1)
        else:
            qty_frac = 1.0
            sell_n = qty

        detail = f"MA1592 {reason} · frac={qty_frac} · {sell_n}/{qty}주"
        mapped = "MARKET_CLOSE" if reason == "EOD" else reason

        classified = classify_exit_reason(
            mapped, profit_loss=profit_loss, profit_loss_rate=profit_loss_rate,
        )
        if classified != mapped:
            detail = f"{reason}→{classified} | {detail}"
            mapped = classified
        else:
            detail = f"{reason} | {detail}"

        if await self._has_any_pending_sell_order(position.id):
            await self._prepare_sell(position.id, mapped)
        if await self._has_pending_sell_order(position.id, for_reason=mapped):
            return

        if use_tp1 and qty_frac < 1.0 and sell_n < qty:
            await self._persist_ma1592_impulse(position.id, code)
            try:
                from utils.ma1592 import get_universe_store
                get_universe_store().set_state(code, "MANAGE_HALF", tp1_filled=True)
            except Exception:
                pass
        else:
            try:
                from utils.ma1592 import get_universe_store
                get_universe_store().set_state(code, "DONE")
            except Exception:
                pass

        await self._execute_sell_order(
            position, current_price, mapped, detail, quantity=sell_n,
        )

    async def _monitor_rwm_exit(
        self,
        position: Position,
        current_price: int,
        peak: int,
        profit_loss,
        profit_loss_rate,
    ) -> None:
        """RWM 밥그릇 청산: 장중 STOP_HARD(stop_loss_price) · 장후 판정된 EXIT_MA20/MAX_HOLD 는 정규장에 전량.

        글로벌 %손절·트레일링·익절 미사용. 판정은 managers/rwm_bowl_scheduler 장후 배치가 저장.
        """
        from utils.rwm_bowl import REASON_KO, check_hard_stop, get_state_store
        from utils.sell_reason_labels import classify_exit_reason

        await self._update_position_tracking(position.id, peak, None)
        if not is_krx_session():
            return

        sell_reason = None
        detail = ""
        hard_px = int(getattr(position, "stop_loss_price", None) or 0)
        pending = get_state_store().pending_exit(int(position.id))
        if check_hard_stop(current_price, hard_px):
            sell_reason = "STOP_HARD"
            detail = f"RWM 하드 손절: 현재 {current_price:,} ≤ {hard_px:,} (MA20×(1−버퍼))"
        elif pending and str(pending.get("exec_from") or "") <= kst_today().isoformat():
            sell_reason = str(pending.get("reason") or "EXIT_MA20")
            ma_n = pending.get("ma_n") or 20
            ma = pending.get("ma") or pending.get("ma20")
            close = pending.get("close")
            when = "장중 현재가" if pending.get("intraday") else "종가"
            detail = (
                f"RWM {REASON_KO.get(sell_reason, sell_reason)}: "
                f"{pending.get('judged_date')} {when} {close} / MA{ma_n} {ma} → 전량"
            )
        if not sell_reason:
            return

        classified = classify_exit_reason(
            sell_reason, profit_loss=profit_loss, profit_loss_rate=profit_loss_rate,
        )
        if classified != sell_reason:
            detail = f"{sell_reason}→{classified} | {detail}"
            sell_reason = classified
        if await self._has_any_pending_sell_order(position.id):
            await self._prepare_sell(position.id, sell_reason)
        if await self._has_pending_sell_order(position.id, for_reason=sell_reason):
            return
        await self._execute_sell_order(position, current_price, sell_reason, detail)

    async def _monitor_ladder_exit(self, position: Position, current_price: int, peak: int) -> None:
        """RSI 매수사다리: 손절점검(손절%·트레일·고점 API) 대상 아님.

        매도 판정(S1~S3·수동)은 managers/rsi_ladder_scheduler 가 15:05 에 계획에 pending_sell 로 기록하고,
        여기서 정규장 중 지정 수량만 매도한다. peak 인자는 호환용(고점 갱신 안 함).
        """
        from utils.rsi_ladder import get_ladder_store, sell_reason_code, sell_rule_label

        _ = peak  # 손절점검 제외 — 고점 추적/DB 갱신 생략
        if not is_krx_session():
            return
        store = get_ladder_store()
        plan = store.open_plan_for(str(position.stock_code or ""))
        pending = (plan or {}).get("pending_sell")
        if not plan or not pending or pending.get("status") != "QUEUED":
            return
        if await self._has_any_pending_sell_order(position.id):
            return
        hold = int(position.buy_quantity or 0)
        qty = min(int(pending.get("qty") or 0), hold)
        rules = list(pending.get("rules") or [])
        if qty <= 0 or not rules:
            pending.update(status="FAILED", error="매도 수량 0")
            store.save()
            return
        reason = sell_reason_code(rules[-1])
        detail = (
            f"매수사다리 {' + '.join(sell_rule_label(r) for r in rules)}: "
            f"{qty}주 / 보유 {hold}주 · 판정가 {int(pending.get('price') or 0):,}"
        )
        pending.update(status="SENT", sent_utc=utc_now_naive().isoformat(timespec="seconds"),
                       sent_at=now_kst().isoformat(timespec="seconds"), sent_qty=qty, pre_hold=hold)
        store.save()
        await self._execute_sell_order(
            position, current_price, reason, detail,
            quantity=None if qty >= hold else qty,
        )

    async def _persist_ma1592_impulse(self, position_id: int, stock_code: str = "") -> None:
        """impulse_seen 스티키 → Position.trailing_armed + 장부."""
        try:
            for db in get_db():
                pos = db.query(Position).filter(Position.id == position_id).first()
                if pos:
                    pos.trailing_armed = True
                    db.commit()
                break
        except Exception:
            pass
        code = (stock_code or "").strip()
        if not code:
            return
        try:
            from utils.ma1592 import get_universe_store
            store = get_universe_store()
            row = store.get(code)
            if row:
                store.set_state(code, row.state or "MANAGE_FULL", impulse_seen=True)
        except Exception:
            pass

    async def _bump_ymgp_tp_stage(self, position_id: int, stage: int) -> None:
        try:
            for db in get_db():
                session: Session = db
                pos = session.query(Position).filter(Position.id == position_id).first()
                if pos:
                    pos.ymgp_tp_stage = int(stage)
                    session.commit()
                break
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] ymgp_tp_stage 갱신 실패: {e}")
