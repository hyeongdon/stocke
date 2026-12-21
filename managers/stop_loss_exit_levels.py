"""손절 매니저 — 청산 레벨·트레일링·고점·ATR 계산."""
import logging
import asyncio
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy.orm import Session
from api.kiwoom_api import KiwoomAPI
from core.models import Position, AutoTradeSettings, get_db
from utils.auto_trade_activity_log import log_activity
from utils.market_hours import is_krx_session, is_stop_loss_monitoring_session
from utils.datetime_kst import kst_today, now_kst, KST
from utils.position_peak_since_buy import (
    buy_time_utc_naive_to_kst,
    max_high_full_holding_days,
    max_high_since_buy_from_intraday_bars,
    resolve_position_peak_price,
)

logger = logging.getLogger(__name__)


class ExitLevelsMixin:
    """청산 레벨 스냅샷과 트레일링/ATR 상태 관리 (StopLossManager 믹스인)."""
    
    async def compute_exit_levels(
        self,
        position: Position,
        live: bool = False,
        holdings_map: Optional[Dict[str, dict]] = None,
    ) -> Dict:
        """청산 레벨 스냅샷. live=False: DB값만(빠름), live=True: API로 현재가·ATR.

        holdings_map을 넘기면 종목마다 잔고 API를 다시 치지 않는다 (대시보드 N+1 방지).
        """
        await self._load_auto_trade_settings()
        s = self.auto_trade_settings
        if not s:
            return {}

        api_live = live and is_stop_loss_monitoring_session()
        if live and not api_live:
            logger.debug(f"손절 모니터 시간 외 — live=false 처리 ({position.stock_name})")

        current_price = position.current_price or position.buy_price
        holding = None
        fetched_live = None
        if api_live:
            try:
                if holdings_map is None:
                    holdings_map, _ = await self._fetch_balance_holdings()
                holding = holdings_map.get(KiwoomAPI.normalize_stock_code(position.stock_code))
                if holding:
                    from utils.eval_pnl import apply_holding_to_position
                    apply_holding_to_position(position, holding)
                    current_price = position.current_price or current_price
                # KRX 외(NXT) 또는 잔고 미반영: 잔고 cur_pr는 종가에 남을 수 있어 통합시세 우선
                if (not holding) or (not is_krx_session()):
                    fetched_live = await asyncio.wait_for(
                        self._get_current_price(position.stock_code), timeout=6.0,
                    )
                    if fetched_live:
                        current_price = fetched_live
                        position.current_price = fetched_live
            except asyncio.TimeoutError:
                logger.warning(f"현재가 조회 타임아웃 — {position.stock_name}")

        buy_price = position.buy_price or current_price
        # live 요청에서만 일봉 고가 API — 대시보드 DB 폴링은 저장된 peak 사용
        peak = await self._resolve_position_peak(
            position, int(current_price), allow_api=api_live,
        )
        # 통합시세로 보정했으면 잔고 lspft(종가 기준)를 쓰지 않음
        holding_for_pl = None if fetched_live else holding
        profit_loss, profit_loss_rate = self._calc_profit(
            position, int(current_price), holding_for_pl,
        )
        position.current_profit_loss = profit_loss
        position.current_profit_loss_rate = profit_loss_rate

        if api_live and position.id and (fetched_live or holding):
            # 잔고 수량·매입 동기화 후, live 현재가·손익을 마지막에 저장 (cur_pr 덮어쓰기 방지)
            if holding:
                await self._sync_position_from_api(position.id, holding)
            await self._update_position_price(
                position.id, int(current_price), profit_loss, profit_loss_rate,
            )

        if position.id and getattr(position, "status", None) == "HOLDING":
            stored_peak = int(getattr(position, "peak_price", None) or buy_price)
            if peak != stored_peak:
                await self._update_position_tracking(position.id, peak, None)
                position.peak_price = peak

        is_breakout = getattr(position, "strategy_key", None) == "breakout"
        is_ymgp = getattr(position, "strategy_key", None) == "ymgp"
        is_jongga = getattr(position, "strategy_key", None) == "jongga"
        if is_breakout:
            tp = self._num(getattr(s, "breakout_trailing_start_pct", None))
        elif is_ymgp:
            tp = self._num(getattr(s, "ymgp_trailing_start_pct", None))
        elif is_jongga:
            tp = self._num(getattr(s, "jongga_trailing_start_pct", None))
        else:
            tp = self._num(s.take_profit_rate)
        trail_start = tp if tp and tp > 0 else None
        peak_rate = self._peak_rate_pct(buy_price, peak)
        trailing_armed, trailing_floor = await self._guard_trailing_arm_state(
            position, buy_price, peak, trail_start,
        )
        trailing_start_price = (
            int(buy_price * (1 + trail_start / 100.0)) if trail_start else None
        )

        atr_stop_mult = self._num(s.atr_mult_stop)
        atr_trail_mult = self._num(s.atr_mult_trail)
        atr_period = int(self._num(s.atr_period) or 14)
        atr = None
        if atr_stop_mult or atr_trail_mult:
            atr, atr_period = await self._resolve_position_atr(
                position, s, allow_api=bool(api_live or live),
            )

        candidates = self._build_stop_candidates(
            s, buy_price, peak, atr,
            trailing_armed=trailing_armed,
            trailing_floor_price=trailing_floor,
            strategy_key=getattr(position, "strategy_key", None),
        )

        eff_reason = None
        eff_stop = None
        if candidates:
            eff_reason, eff_stop, _ = max(candidates, key=lambda x: x[1])

        stored_stop = int(getattr(position, "stop_loss_price", None) or 0) or None
        effective = int(eff_stop) if eff_stop else stored_stop

        dist_pct = None
        if effective and current_price:
            dist_pct = (current_price - effective) / current_price * 100

        peak_drop_amount = None
        peak_drop_pct = None
        if peak and current_price and peak > 0:
            peak_drop_amount = max(0, int(peak) - int(current_price))
            peak_drop_pct = round(peak_drop_amount / peak * 100, 2)

        trailing_stop_pct = self._num(
            getattr(s, "breakout_trailing_pct", None)
            if is_breakout
            else (
                getattr(s, "jongga_trailing_pct", None)
                if is_jongga
                else (
                    getattr(s, "ymgp_trailing_pct", None)
                    if is_ymgp
                    else s.trailing_stop_pct
                )
            )
        )
        level_rows = []
        for reason, price, method in candidates:
            level_rows.append({
                "reason": reason,
                "price": int(price),
                "method": method,
            })

        if is_breakout:
            sl_rate = self._num(getattr(s, "breakout_stop_loss_pct", None))
        elif is_jongga:
            sl_rate = self._num(getattr(s, "jongga_stop_loss_pct", None))
        elif is_ymgp:
            sl_rate = self._num(getattr(s, "ymgp_stop_loss_pct", None))
        else:
            sl_rate = self._num(s.stop_loss_rate)
        stop_loss_price_pct = (
            int(buy_price * (1 - abs(sl_rate) / 100.0)) if sl_rate and buy_price else None
        )

        soft_snap = self._soft_confirm_snapshot(position, s)
        if api_live and self._uses_legacy_ema_exit(position) and current_price:
            await self._eval_legacy_ema_exit(position, int(current_price), s)
        ema_snap = self._legacy_ema_snapshot_payload(position)

        return {
            "current_price": int(current_price),
            "peak_price": int(peak),
            "profit_loss": profit_loss,
            "profit_loss_rate": round(profit_loss_rate, 2),
            "atr": round(atr, 1) if atr else None,
            "atr_period": atr_period,
            "atr_mult_stop": atr_stop_mult,
            "atr_mult_trail": atr_trail_mult,
            "trailing_start_rate": trail_start,
            "trailing_start_price": trailing_start_price,
            "trailing_active": trailing_armed,
            "trailing_armed": trailing_armed,
            "trailing_floor_price": trailing_floor,
            "take_profit_price": trailing_start_price,
            "take_profit_rate": tp,
            "effective_stop_price": effective,
            "effective_stop_reason": eff_reason,
            "stop_loss_rate": sl_rate,
            "stop_loss_price_pct": stop_loss_price_pct,
            "stored_stop_loss_price": stored_stop,
            "stop_distance_pct": round(dist_pct, 2) if dist_pct is not None else None,
            "peak_drop_amount": peak_drop_amount,
            "peak_drop_pct": peak_drop_pct,
            "trailing_stop_pct": trailing_stop_pct,
            "breakout_level_kind": getattr(position, "breakout_level_kind", None),
            "breakout_level_price": getattr(position, "breakout_level_price", None),
            **soft_snap,
            **ema_snap,
            "levels": level_rows,
            "liquidate_time": getattr(s, "liquidate_time", None) if getattr(s, "liquidate_before_close", False) else None,
            "levels_live": api_live,
        }

    def _soft_confirm_snapshot(
        self,
        position: Position,
        settings: Optional["AutoTradeSettings"],
    ) -> Dict[str, Any]:
        """상따·돌파 포지션의 SOFT 연속 확인 횟수 (손절 루프 메모리 카운터)."""
        strat = (getattr(position, "strategy_key", None) or "").strip().lower()
        if strat not in ("sangtta", "breakout"):
            return {}
        polls = max(1, int(getattr(settings, "soft_confirm_polls", 3) or 3)) if settings else 3
        pid = getattr(position, "id", None)
        if strat == "sangtta":
            count = int(self._sangtta_soft_counters.get(pid, 0) or 0) if pid else 0
            label = "상한가 이탈·급락"
        else:
            count = int(self._breakout_soft_counters.get(pid, 0) or 0) if pid else 0
            label = "구조 이탈"
        return {
            "soft_confirm_count": count,
            "soft_confirm_polls": polls,
            "soft_confirm_label": label,
        }

    @staticmethod
    def _is_legacy_position(position: Position) -> bool:
        from utils.market_risk_gate import normalize_strategy_key
        return normalize_strategy_key(getattr(position, "strategy_key", None)) == "legacy"

    @staticmethod
    def _uses_legacy_ema_exit(position: Position) -> bool:
        """5분 EMA 이탈 SOFT — 거래대금(레거시)·수급 돌파·상따 공통."""
        from utils.market_risk_gate import normalize_strategy_key
        key = normalize_strategy_key(getattr(position, "strategy_key", None))
        return key in ("legacy", "breakout", "sangtta")

    def _legacy_ema_snapshot_payload(self, position: Position) -> Dict[str, Any]:
        pid = getattr(position, "id", None)
        snap = self._legacy_ema_state.get(pid) if pid else None
        if not snap or snap.get("ema") is None:
            return {}
        return {
            "legacy_ema": snap.get("ema"),
            "legacy_ema_period": snap.get("period"),
            "legacy_ema_below": bool(snap.get("below")),
            "legacy_ema_consecutive": int(snap.get("consecutive") or 0),
            "legacy_ema_soft_min": snap.get("soft_minutes"),
            "legacy_ema_label": (
                f"EMA{int(snap.get('period') or 90)} 이탈"
            ),
        }

    async def _eval_legacy_ema_exit(
        self,
        position: Position,
        current_price: int,
        settings: Optional[AutoTradeSettings],
    ) -> Optional[Dict[str, Any]]:
        """5분 EMA 이탈 SOFT(레거시·수급돌파·상따). 차트 없거나 비활성이면 None."""
        from utils.legacy_ema_exit import evaluate_legacy_ema_soft_exit, legacy_ema_exit_params
        from utils.ema_fractal import drop_forming_minute_bar

        enabled, period, soft_min, band_pct = legacy_ema_exit_params(settings)
        if not enabled:
            pid = getattr(position, "id", None)
            if pid:
                self._legacy_ema_state.pop(pid, None)
            return None
        try:
            code = KiwoomAPI.normalize_stock_code(position.stock_code or "")
            # 키움 영웅문 EMA와 시드 오차를 최소화하도록 충분한 과거 봉을 예열한다.
            # 5분봉 900개는 API 1회 응답 범위이며 캐시(25초)를 종목별로 재사용한다.
            need = max(900, int(period) + int(soft_min) + 40)
            raw = await self.kiwoom_api.get_stock_chart_data(
                code, "5M", max_bars=need, cache_ttl_sec=25,
            )
            bars = drop_forming_minute_bar(raw or [], interval_minutes=5)
            result = evaluate_legacy_ema_soft_exit(
                bars,
                float(current_price or 0),
                now=now_kst(),
                period=period,
                soft_minutes=soft_min,
                band_pct=band_pct,
                buy_time=buy_time_utc_naive_to_kst(getattr(position, "buy_time", None)),
            )
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] EMA 판정 오류 {position.stock_name}: {e}")
            return None
        pid = getattr(position, "id", None)
        if pid:
            self._legacy_ema_state[pid] = result
        return result

    @staticmethod
    def _num(v) -> Optional[float]:
        """설정값을 float로 안전 변환. None/빈문자/변환실패는 None."""
        try:
            if v is None or v == "":
                return None
            return float(v)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _peak_rate_pct(buy_price: int, peak: int) -> float:
        if not buy_price:
            return 0.0
        return (peak - buy_price) / buy_price * 100

    async def _resolve_position_peak(
        self,
        position: Position,
        current_price: int,
        *,
        allow_api: bool = True,
    ) -> int:
        """진입 후 고점 — 저장값·현재가·매수 시각 이후 차트 고가만 반영."""
        buy_price = int(position.buy_price or current_price or 0)
        stored = int(getattr(position, "peak_price", None) or buy_price)
        since_buy_high = 0

        if allow_api:
            code = KiwoomAPI.normalize_stock_code(position.stock_code or "")
            if code:
                since_buy_high = await self._fetch_peak_high_since_buy(position, code)

        peak = resolve_position_peak_price(
            buy_price=buy_price,
            current_price=int(current_price or 0),
            stored_peak=stored,
            since_buy_high=since_buy_high,
            allow_api=allow_api,
        )

        if allow_api and stored > peak:
            logger.info(
                f"🛡️ [STOP_LOSS] 고점 보정 — {position.stock_name}: "
                f"stored {stored:,} → {peak:,} (매수 이후 고점만)"
            )

        return peak

    async def _fetch_peak_high_since_buy(self, position: Position, code: str) -> int:
        """매수 시각(KST) 이후 분봉·중간 일봉 고가."""
        buy_kst = buy_time_utc_naive_to_kst(getattr(position, "buy_time", None))
        if buy_kst is None:
            return 0

        buy_iso = buy_kst.isoformat()
        cached = self._since_buy_peak_cache.get(code)
        now_mono = time.monotonic()
        if (
            cached
            and cached[1] == buy_iso
            and (now_mono - cached[2]) < self._since_buy_peak_cache_ttl_sec
        ):
            return cached[0]

        buy_date = buy_kst.date()
        today = kst_today()
        peak = 0
        session_open = datetime(
            buy_date.year, buy_date.month, buy_date.day, 9, 0, tzinfo=KST,
        )

        try:
            daily_bars = await self.kiwoom_api.get_stock_chart_data(
                code, "1D", allow_off_hours=True,
            )
            peak = max(peak, max_high_full_holding_days(daily_bars, buy_date, today))
        except Exception as e:
            logger.debug(f"🛡️ [STOP_LOSS] 일봉 고가 조회 실패 {position.stock_name}: {e}")

        intraday_dates = []
        if buy_date == today:
            intraday_dates.append(today)
        else:
            intraday_dates.append(buy_date)
            if today > buy_date:
                intraday_dates.append(today)

        for trade_date in intraday_dates:
            try:
                result = await self.kiwoom_api.get_intraday_chart_for_date(
                    code, trade_date.isoformat(), tic_scope="15",
                )
                bars = result.get("bars") or []
                if trade_date == buy_date:
                    cutoff = buy_kst
                else:
                    cutoff = session_open.replace(
                        year=trade_date.year,
                        month=trade_date.month,
                        day=trade_date.day,
                    )
                peak = max(
                    peak,
                    max_high_since_buy_from_intraday_bars(bars, cutoff),
                )
            except Exception as e:
                logger.debug(
                    f"🛡️ [STOP_LOSS] 분봉 고가 조회 실패 {position.stock_name} "
                    f"{trade_date}: {e}"
                )

        self._since_buy_peak_cache[code] = (peak, buy_iso, now_mono)
        return peak

    async def _disarm_trailing(self, position: Position, *, reason: str) -> None:
        """잘못 활성화된 트레일링 해제."""
        if not getattr(position, "id", None):
            return
        try:
            changed = False
            for db in get_db():
                session: Session = db
                p = session.query(Position).filter(Position.id == position.id).first()
                if not p:
                    break
                if p.trailing_armed or p.trailing_floor_price:
                    p.trailing_armed = False
                    p.trailing_floor_price = None
                    changed = True
                    session.commit()
                break
            if changed:
                position.trailing_armed = False
                position.trailing_floor_price = None
                logger.warning(
                    f"🛡️ [STOP_LOSS] 트레일링 해제 — {position.stock_name}: {reason}"
                )
                log_activity(
                    "SELL",
                    f"트레일링 해제 — {position.stock_name}: {reason}",
                    "warn",
                    stock_code=position.stock_code,
                )
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 트레일링 해제 오류 {position.stock_name}: {e}")

    async def _guard_trailing_arm_state(
        self,
        position: Position,
        buy_price: int,
        peak: int,
        trail_start_val: Optional[float],
    ) -> Tuple[bool, Optional[int]]:
        """시작% 도달 시 armed+floor. 한 번 잠긴 바닥은 고점 보정으로 해제하지 않음."""
        return self._resolve_trailing_state(
            position, buy_price, peak, trail_start_val,
        )

    @staticmethod
    def _trailing_floor_price(buy_price: int, trail_start_rate: float) -> int:
        return int(buy_price * (1 + trail_start_rate / 100.0))

    def _resolve_trailing_state(
        self,
        position: Position,
        buy_price: int,
        peak: int,
        trail_start_rate: Optional[float],
    ) -> Tuple[bool, Optional[int]]:
        """패턴 B: 시작% 도달 시 armed + floor 잠금. armed 후 바닥 유지(추가매수 시에만 상향)."""
        stored_armed = bool(getattr(position, "trailing_armed", False))
        stored_floor = getattr(position, "trailing_floor_price", None)

        if trail_start_rate is None or trail_start_rate <= 0:
            return True, None

        peak_rate = self._peak_rate_pct(buy_price, peak)
        if stored_armed:
            floor = self._trailing_floor_for_buy(
                buy_price, trail_start_rate, stored_floor, peak,
            )
            return True, floor

        if peak_rate >= trail_start_rate:
            return True, self._trailing_floor_price(buy_price, trail_start_rate)

        return False, None

    def _trailing_floor_for_buy(
        self,
        buy_price: int,
        trail_start_rate: float,
        stored_floor: Optional[int],
        peak: int,
    ) -> int:
        """평균단가×시작% 바닥 — 고점이 그 가격 이상일 때만 상향(바닥>현재가 즉시청산 방지)."""
        target = self._trailing_floor_price(buy_price, trail_start_rate)
        old = int(stored_floor or 0)
        if peak < target:
            return old if old > 0 else target
        return max(old, target) if old > 0 else target

    async def _persist_trailing_floor(
        self,
        position_id: int,
        floor_price: int,
        *,
        arm: bool = False,
    ) -> None:
        """트레일링 바닥 저장 — 최초 활성화 또는 평균단가 상승 시 바닥 상향."""
        try:
            for db in get_db():
                session: Session = db
                p = session.query(Position).filter(Position.id == position_id).first()
                if not p:
                    break
                new_floor = int(floor_price)
                old_floor = int(p.trailing_floor_price or 0)
                changed = False
                if arm and not p.trailing_armed:
                    p.trailing_armed = True
                    changed = True
                if new_floor > old_floor:
                    p.trailing_floor_price = new_floor
                    changed = True
                if not changed:
                    break
                session.commit()
                if arm and not old_floor:
                    logger.info(
                        f"🛡️ [STOP_LOSS] 트레일링 활성 — {p.stock_name} "
                        f"바닥 {new_floor:,}원"
                    )
                elif new_floor > old_floor:
                    logger.info(
                        f"🛡️ [STOP_LOSS] 트레일링 바닥 상향 — {p.stock_name} "
                        f"{old_floor:,}→{new_floor:,}원 (평단+시작%, 고점 확인 후)"
                    )
                break
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 트레일링 바닥 저장 오류: {e}")

    async def refresh_trailing_floor_for_position(self, position_id: int) -> None:
        """추가매수 등으로 평균단가가 바뀐 뒤 트레일링 바닥 재계산."""
        await self._load_auto_trade_settings()
        s = self.auto_trade_settings
        if not s:
            return
        try:
            for db in get_db():
                session: Session = db
                p = session.query(Position).filter(Position.id == position_id).first()
                if not p or p.status not in ("HOLDING", "TRAILING"):
                    return
                sk = (getattr(p, "strategy_key", None) or "").strip().lower()
                if sk == "breakout":
                    trail_start = self._num(getattr(s, "breakout_trailing_start_pct", None))
                elif sk == "ymgp":
                    trail_start = self._num(getattr(s, "ymgp_trailing_start_pct", None))
                elif sk == "jongga":
                    trail_start = self._num(getattr(s, "jongga_trailing_start_pct", None))
                else:
                    trail_start = self._num(s.take_profit_rate)
                if not trail_start or trail_start <= 0:
                    return
                buy_price = int(p.buy_price or 0)
                if buy_price <= 0:
                    return
                peak = max(
                    int(getattr(p, "peak_price", None) or buy_price),
                    int(p.current_price or buy_price),
                )
                armed, floor = self._resolve_trailing_state(p, buy_price, peak, trail_start)
                if not armed or not floor:
                    return
                await self._persist_trailing_floor(
                    position_id,
                    int(floor),
                    arm=not bool(getattr(p, "trailing_armed", False)),
                )
                return
        except Exception as e:
            logger.error(f"🛡️ [STOP_LOSS] 트레일링 바닥 갱신 오류 position_id={position_id}: {e}")

    async def _persist_trailing_armed(self, position_id: int, floor_price: int):
        """트레일링 최초 활성화 (하위 호환)."""
        await self._persist_trailing_floor(position_id, floor_price, arm=True)

    def _build_stop_candidates(
        self,
        settings: AutoTradeSettings,
        buy_price: int,
        peak: int,
        atr: Optional[float],
        *,
        trailing_armed: bool = False,
        trailing_floor_price: Optional[int] = None,
        strategy_key: Optional[str] = None,
    ) -> List[Tuple[str, float, str]]:
        """손절·트레일·수익잠금 후보. %·ATR을 모두 포함하고 유효선은 최고가(가장 타이트)."""
        candidates: List[Tuple[str, float, str]] = []
        floor = int(trailing_floor_price) if trailing_floor_price else None

        def _apply_trail_floor(raw: float) -> float:
            if floor is not None:
                return max(raw, float(floor))
            return raw

        is_breakout = (strategy_key or "").strip().lower() == "breakout"
        is_ymgp = (strategy_key or "").strip().lower() == "ymgp"
        is_jongga = (strategy_key or "").strip().lower() == "jongga"
        is_fractal = (strategy_key or "").strip().lower() == "fractal"
        if is_fractal or (strategy_key or "").strip().lower() in ("rwm_bowl", "rsi_ladder"):
            return []
        if is_breakout:
            sl = self._num(getattr(settings, "breakout_stop_loss_pct", None))
        elif is_ymgp:
            sl = self._num(getattr(settings, "ymgp_stop_loss_pct", None))
        elif is_jongga:
            sl = self._num(getattr(settings, "jongga_stop_loss_pct", None))
        else:
            sl = self._num(settings.stop_loss_rate)
        if sl:
            candidates.append(("STOP_LOSS", buy_price * (1 - abs(sl) / 100.0), "PCT"))

        atr_stop_mult = self._num(settings.atr_mult_stop)
        if not is_breakout and not is_ymgp and not is_jongga and atr and atr_stop_mult:
            candidates.append(("STOP_LOSS", buy_price - atr * atr_stop_mult, "ATR"))

        lock_trigger = self._num(settings.profit_lock_trigger)
        if lock_trigger:
            peak_rate = self._peak_rate_pct(buy_price, peak)
            if peak_rate >= lock_trigger:
                lock_floor = self._num(settings.profit_lock_floor)
                lock_floor = 0.0 if lock_floor is None else lock_floor
                candidates.append(("PROFIT_LOCK", buy_price * (1 + lock_floor / 100.0), "PCT"))

        if trailing_armed:
            if is_breakout:
                tr = self._num(getattr(settings, "breakout_trailing_pct", None))
            elif is_ymgp:
                tr = self._num(getattr(settings, "ymgp_trailing_pct", None))
            elif is_jongga:
                tr = self._num(getattr(settings, "jongga_trailing_pct", None))
            else:
                tr = self._num(settings.trailing_stop_pct)
            if tr:
                raw = peak * (1 - tr / 100.0)
                candidates.append(("TRAILING", _apply_trail_floor(raw), "PCT"))

            atr_trail_mult = self._num(settings.atr_mult_trail)
            if not is_breakout and not is_jongga and atr and atr_trail_mult:
                raw = peak - atr * atr_trail_mult
                candidates.append(("TRAILING", _apply_trail_floor(raw), "ATR"))

        return candidates

    def _calc_profit(self, position: Position, current_price: int, holding: Optional[dict] = None):
        """키움 API 평가손익(pl_amt) 우선."""
        from utils.eval_pnl import calc_profit_for_position

        return calc_profit_for_position(position, current_price, holding)

    async def _snapshot_buy_atr(
        self, stock_code: str, settings: Optional[AutoTradeSettings],
    ) -> Tuple[Optional[float], Optional[int]]:
        """매수 시점 ATR — 포지션 생성 시 1회 조회·저장."""
        if not settings:
            return None, None
        if not self._num(settings.atr_mult_stop) and not self._num(settings.atr_mult_trail):
            return None, None
        period = int(self._num(settings.atr_period) or 14)
        code = KiwoomAPI.normalize_stock_code(stock_code)
        atr = await self._get_atr_cached(code, period)
        if atr is None:
            atr = await self._compute_atr(code, period)
        if atr is not None and float(atr) > 0:
            return float(atr), period
        return None, None

    async def _resolve_position_atr(
        self,
        position: Position,
        settings: AutoTradeSettings,
        *,
        allow_api: bool,
    ) -> Tuple[Optional[float], int]:
        """포지션 ATR — 매수 스냅샷 우선, 없으면(구 포지션) API."""
        period = int(self._num(settings.atr_period) or 14)
        stored = getattr(position, "buy_atr", None)
        if stored is not None and float(stored) > 0:
            return float(stored), int(getattr(position, "buy_atr_period", None) or period)
        if not allow_api:
            return None, period
        if not self._num(settings.atr_mult_stop) and not self._num(settings.atr_mult_trail):
            return None, period
        try:
            atr = await asyncio.wait_for(
                self._get_atr_cached(position.stock_code, period), timeout=10.0,
            )
        except asyncio.TimeoutError:
            logger.warning(f"ATR 조회 타임아웃 — {position.stock_name}")
            atr = None
        return (float(atr) if atr and float(atr) > 0 else None), period

    async def _get_atr_cached(self, stock_code: str, period: int = 14) -> Optional[float]:
        """일봉 ATR — 종목·기간당 하루 1회 API 조회, 장외엔 당일 캐시 재사용."""
        code = KiwoomAPI.normalize_stock_code(stock_code)
        key = f"{code}:{period}"
        today = kst_today()
        cached = self._atr_daily_cache.get(key)
        if cached and cached[1] == today:
            return cached[0]
        if not is_krx_session():
            if cached:
                logger.debug(f"🛡️ [STOP_LOSS] 장외 — ATR 캐시 사용 ({code})")
                return cached[0]
            return None
        atr = await self._compute_atr(code, period)
        if atr is not None:
            self._atr_daily_cache[key] = (atr, today)
        return atr

    async def _compute_atr(
        self, stock_code: str, period: int = 14, *, allow_off_hours: bool = False,
    ) -> Optional[float]:
        """일봉 기반 ATR 계산. 실패 시 None(→ 고정% 폴백)."""
        try:
            need = period + 2
            data = await self.kiwoom_api.get_stock_chart_data(
                stock_code, "1D", max_bars=need, allow_off_hours=allow_off_hours,
            )
            if not data or len(data) < period + 1:
                return None
            rows = sorted(data, key=lambda x: str(x.get('timestamp', '')))
            trs, prev_close = [], None
            for r in rows:
                h = abs(float(r.get('high') or 0))
                l = abs(float(r.get('low') or 0))
                c = abs(float(r.get('close') or 0))
                if h <= 0 or l <= 0:
                    if c > 0:
                        prev_close = c
                    continue
                tr = (h - l) if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))
                trs.append(tr)
                prev_close = c
            if len(trs) < period:
                return None
            atr = sum(trs[-period:]) / period
            return atr if atr > 0 else None
        except Exception as e:
            logger.warning(f"🛡️ [STOP_LOSS] ATR 계산 실패 {stock_code}: {e}")
            return None
