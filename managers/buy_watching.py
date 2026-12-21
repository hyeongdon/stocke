"""매수 실행기 — 관측(WATCHING) 신호 재평가."""
import logging
import asyncio
from typing import Dict, List, Optional
from sqlalchemy.orm import Session
from core.models import PendingBuySignal, get_db
from core.config import get_account_mode
from utils.debug_tracer import debug_tracer
from utils.auto_trade_engine import (
    classify_breakout_wait_kind,
    evaluate_gate_pack,
    is_breakout_watching_reason,
    parse_signal_meta,
)
from managers.signal_manager import signal_manager
from utils.auto_trade_activity_log import log_activity
from utils import engine_heartbeat

logger = logging.getLogger(__name__)


class WatchingSignalsMixin:
    """WATCHING 신호 주기 재평가 (BuyOrderExecutor 믹스인)."""

    @staticmethod
    def _normalize_watch_pack(strategy: str, pack: str) -> Optional[str]:
        """WATCHING 게이트에서 사용할 전략 패키지명을 정규화한다."""
        strategy_key = (strategy or "").strip().lower()
        pack_key = (pack or "").strip().lower()
        mapping = {
            "breakout": "oversold_breakout",
            "sangtta": "sangtta_breakout",
            "jongga": "jongga_closing",
            "fractal": "ema_fractal_pullback",
            "ymgp": "ymgp",
        }
        if strategy_key in mapping:
            return mapping[strategy_key]
        if pack_key in {
            "oversold_breakout",
            "sangtta_breakout",
            "jongga_closing",
            "ema_fractal_pullback",
            "yeokmaegongpa",
        }:
            return {
                "oversold_breakout": "oversold_breakout",
                "sangtta_breakout": "sangtta_breakout",
                "jongga_closing": "jongga_closing",
                "ema_fractal_pullback": "ema_fractal_pullback",
                "yeokmaegongpa": "ymgp",
            }[pack_key]
        return None
    
    @debug_tracer.trace_async(component="BUY_EXECUTOR")
    async def _process_watching_signals(self):
        """관측(WATCHING) 신호 — 유니버스와 무관하게 차트 재평가 후 PENDING 승격 또는 만료."""
        try:
            watching = await self._get_watching_signals()
            if not watching:
                return
            logger.info(f"💰 [BUY_EXECUTOR] 관측 신호 {len(watching)}개 재평가")
            for signal in watching:
                engine_heartbeat.beat(engine_heartbeat.BUY_EXECUTOR, "관측재평가")
                try:
                    await self._process_watching_signal(signal)
                except Exception as e:
                    logger.error(f"💰 [BUY_EXECUTOR] WATCHING 처리 오류 (ID: {signal.id}): {e}")
                await asyncio.sleep(2)
        except Exception as e:
            logger.error(f"💰 [BUY_EXECUTOR] 관측 신호 처리 중 오류: {e}")

    async def _get_watching_signals(self) -> List[PendingBuySignal]:
        signals: List[PendingBuySignal] = []
        for db in get_db():
            try:
                session: Session = db
                signals = (
                    session.query(PendingBuySignal)
                    .filter(PendingBuySignal.status == "WATCHING")
                    .order_by(PendingBuySignal.detected_at.asc())
                    .all()
                )
                signals = [
                    signal for signal in signals
                    if getattr(signal, "account_mode", None) in (None, get_account_mode())
                ]
                break
            except Exception as e:
                logger.error(f"💰 [BUY_EXECUTOR] WATCHING 조회 오류: {e}")
                continue
        return signals

    async def _refresh_watching_meta(
        self,
        signal_id: int,
        *,
        wait_kind: str,
        wait_reason: str,
        ctx: Dict,
        price: int,
    ) -> None:
        """WATCHING 유지 — transient_defer 카운트 증가 없음."""
        for db in get_db():
            session: Session = db
            signal = session.query(PendingBuySignal).filter(
                PendingBuySignal.id == signal_id
            ).first()
            if not signal or signal.status != "WATCHING":
                return
            meta = parse_signal_meta(signal)
            meta.update({k: v for k, v in (ctx or {}).items() if v is not None})
            meta["wait_kind"] = wait_kind
            meta["wait_reason"] = wait_reason
            meta["order_ready"] = False
            meta["current_price"] = price
            meta.pop("transient_defer_count", None)
            signal.additional_data = meta
            signal.failure_reason = None
            session.commit()
            logger.info(
                f"💰 [BUY_EXECUTOR] WATCHING 유지 ID {signal_id}: {wait_reason}"
            )
            break

    async def _process_watching_signal(self, signal: PendingBuySignal):
        """WATCHING 1건: 게이트 통과 시 PENDING 승격(+즉시 매수 시도), 대기 유지, 그 외 FAILED."""
        meta = parse_signal_meta(signal)
        strategy = str(meta.get("strategy") or "")
        pack = str(meta.get("gate_pack") or "")
        resolved_pack = self._normalize_watch_pack(strategy, pack)

        if resolved_pack == "ymgp":
            await self._update_signal_status(
                signal.id, "EXPIRED", "역매공파 전략 폐기"
            )
            return
        if resolved_pack is None:
            # 레거시 등은 WATCHING 미사용 — 정리
            await self._update_signal_status(
                signal.id, "EXPIRED", "관측 대상 아님"
            )
            return
        pack = resolved_pack

        current_price = await self._get_current_price(signal.stock_code)
        if not current_price:
            logger.warning(
                f"💰 [BUY_EXECUTOR] WATCHING 시세 없음 — 유지 {signal.stock_name}"
            )
            return

        change_rate = meta.get("change_rate")
        ctx = dict(meta)
        gate_ok, gate_reason = await evaluate_gate_pack(
            self.kiwoom_api,
            self.auto_trade_settings,
            pack,
            signal.stock_code,
            current_price,
            change_rate=change_rate,
            ctx=ctx,
            skip_time_check=True,
            update_soft_streak=False,
        )

        if gate_ok:
            ok, msg = await signal_manager.promote_watching_to_pending(
                signal.id,
                additional_data={
                    **{k: ctx.get(k) for k in (
                        "level_price", "level_kind", "day_volume", "prev_volume",
                        "volume_ratio", "confirm_close", "confirm_high",
                        "entry_confirm_mode", "ma20",
                        "stop_price", "take_profit_price", "ema50_at_entry",
                        "fractal_rr", "fractal_checks",
                    ) if ctx.get(k) is not None},
                    "current_price": current_price,
                    "change_rate": change_rate,
                    "promoted_from": "WATCHING",
                },
            )
            if not ok:
                logger.warning(
                    f"💰 [BUY_EXECUTOR] WATCHING 승격 실패 ID {signal.id}: {msg}"
                )
                return
            log_activity(
                "BUY",
                f"관측→매수대기 승격 {signal.stock_name}: {gate_reason}",
                "info",
                stock_code=signal.stock_code,
            )
            # 승격 직후 같은 사이클로 매수 시도
            for db in get_db():
                session: Session = db
                promoted = session.query(PendingBuySignal).filter(
                    PendingBuySignal.id == signal.id
                ).first()
                if promoted and promoted.status == "PENDING":
                    await self._process_single_signal(promoted)
                break
            return

        wait_kind = classify_breakout_wait_kind(gate_reason)
        if wait_kind and is_breakout_watching_reason(gate_reason):
            await self._refresh_watching_meta(
                signal.id,
                wait_kind=wait_kind,
                wait_reason=gate_reason,
                ctx=ctx,
                price=current_price,
            )
            return

        from utils.ema_fractal import is_fractal_wait_reason
        if strategy == "fractal" and is_fractal_wait_reason(gate_reason):
            await self._refresh_watching_meta(
                signal.id,
                wait_kind="fractal_setup",
                wait_reason=gate_reason,
                ctx=ctx,
                price=current_price,
            )
            return

        # 유예 만료·레벨 이탈 등 → FAILED (주문 로그에 실패로 남음)
        reason = f"관측 종료: {gate_reason}"
        log_activity(
            "BUY",
            f"관측 종료 {signal.stock_name}: {gate_reason}",
            "warn",
            stock_code=signal.stock_code,
        )
        await self._update_signal_status(signal.id, "FAILED", reason)
