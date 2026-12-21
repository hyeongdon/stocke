"""자동매매 스캐너 — MA1592 분할 매수 레그와 피라미딩 추가매수."""
import asyncio
import logging
from typing import Dict
from api.kiwoom_api import KiwoomAPI
from core.models import AutoTradeSettings, Position, get_db
from managers.signal_manager import SignalType, signal_manager
from utils.auto_trade_activity_log import log_activity
from managers.scanner_helpers import AUTO_TRADE_CONDITION_ID

logger = logging.getLogger(__name__)


class ScaleAddsMixin:
    """보유 종목 추가매수 스캔 (AutoTradeScanner 믹스인)."""

    async def _scan_ma1592_scale_legs(self, settings: AutoTradeSettings) -> int:
        """MA1592 2·3차 분할 추가매수 (15분 이격 → 15선 눌림)."""
        if not getattr(settings, "use_ma1592", False):
            return 0
        from utils.auto_trade_engine import evaluate_gate_pack
        from utils.ma1592 import get_universe_store, params_from_settings

        p = params_from_settings(settings)
        if str(p.get("hold_mode") or "") != "scale_in_gc":
            return 0

        store = get_universe_store()
        created = 0
        for code in list(store.manage_codes()):
            code = KiwoomAPI.normalize_stock_code(code)
            urec = store.get(code)
            if not urec or int(urec.entry_leg or 0) < 1 or int(urec.entry_leg or 0) >= 3:
                continue
            if await self._has_pending_signal_only(code):
                continue
            if await self._in_cooldown(code, min(60, int(settings.reorder_cooldown_sec or 300))):
                continue

            pos = None
            for db in get_db():
                pos = (
                    db.query(Position)
                    .filter(
                        Position.stock_code == code,
                        Position.status == "HOLDING",
                        Position.strategy_key == "ma1592",
                    )
                    .first()
                )
                break
            if not pos:
                continue

            price = await self.kiwoom_api.get_current_price(code, allow_off_hours=True) or int(pos.buy_price or 0)
            if not price:
                continue
            name = pos.stock_name or urec.stock_name or code
            gate_ctx: Dict[str, Any] = {
                "stock_name": name,
                "equity": None,
            }
            gate_ok, gate_reason = await evaluate_gate_pack(
                self.kiwoom_api,
                settings,
                "ma1592_scale",
                code,
                int(price),
                ctx=gate_ctx,
                skip_time_check=True,
            )
            if not gate_ok:
                logger.debug(f"📈 [AUTO_SCANNER] MA1592 분할 대기 {name}: {gate_reason}")
                continue

            entry_leg = int(gate_ctx.get("entry_leg") or gate_ctx.get("ma1592_entry_leg") or 2)
            ok, msg = await signal_manager.create_signal_detail(
                condition_id=AUTO_TRADE_CONDITION_ID,
                stock_code=code,
                stock_name=name,
                signal_type=SignalType.STRATEGY,
                additional_data={
                    "current_price": int(price),
                    "source": f"ma1592_leg{entry_leg}",
                    "strategy": "ma1592",
                    "gate_pack": "ma1592_scale",
                    "is_add_buy": True,
                    "entry_leg": entry_leg,
                    "ma1592_entry_leg": entry_leg,
                    "suggested_qty": gate_ctx.get("suggested_qty"),
                    "planned_qty": gate_ctx.get("planned_qty") or urec.planned_qty,
                    "stop_price": gate_ctx.get("stop_price"),
                    "take_profit_price": gate_ctx.get("take_profit_price") or gate_ctx.get("tp1_price"),
                    "tp1_price": gate_ctx.get("tp1_price"),
                    "tp1_frac": gate_ctx.get("tp1_frac"),
                    "prev_high": gate_ctx.get("prev_high"),
                    "ma15": gate_ctx.get("ma15"),
                    "ma92": gate_ctx.get("ma92"),
                    "reason": gate_ctx.get("reason"),
                    "ma1592_scale": gate_ctx.get("ma1592_scale"),
                    "order_ready": True,
                },
            )
            if ok:
                info = (
                    f"MA1592 {entry_leg}차 신호: {name}({code}) · "
                    f"{gate_ctx.get('reason') or gate_reason}"
                )
                logger.info(f"📈 [AUTO_SCANNER] {info}")
                log_activity("SCANNER", info, "info", stock_code=code)
                created += 1
            else:
                logger.warning(f"📈 [AUTO_SCANNER] MA1592 {entry_leg}차 신호 실패: {msg}")
        return created

    async def _scan_pyramiding_adds(self, settings: AutoTradeSettings) -> int:
        """보유 종목 추가매수(피라미딩) 신호."""
        if (settings.sizing_method or "FIXED").upper() != "PYRAMIDING":
            return 0
        trigger = settings.add_buy_trigger
        if trigger is None or not settings.add_buy_amount:
            return 0

        created = 0
        positions = []
        for db in get_db():
            positions = db.query(Position).filter(Position.status == "HOLDING").all()
            break

        for pos in positions:
            if await self._in_cooldown(pos.stock_code, settings.reorder_cooldown_sec or 300):
                continue
            pending = await self._has_pending_signal_only(pos.stock_code)
            if pending:
                continue

            price = await self.kiwoom_api.get_current_price(pos.stock_code, allow_off_hours=True)
            if not price or not pos.buy_price:
                continue
            profit_rate = (price - pos.buy_price) / pos.buy_price * 100
            if profit_rate < float(trigger):
                continue

            ok = await signal_manager.create_signal(
                condition_id=AUTO_TRADE_CONDITION_ID,
                stock_code=pos.stock_code,
                stock_name=pos.stock_name,
                signal_type=SignalType.AUTO_TRADE,
                additional_data={
                    "current_price": price,
                    "change_rate": profit_rate,
                    "source": "pyramiding_add",
                    "is_add_buy": True,
                    "strategy": getattr(pos, "strategy_key", None) or "legacy",
                },
            )
            if ok:
                created += 1
                msg = f"추가매수 신호: {pos.stock_name} 수익률={profit_rate:.2f}%"
                logger.info(f"📈 [AUTO_SCANNER] {msg}")
                log_activity("SCANNER", msg, "info", stock_code=pos.stock_code)
            await asyncio.sleep(2)
        return created
