"""RSI 저점 매수사다리(-5%) 스케줄러 (docs/PRD_RSI_LADDER.md).

- 장중(09:00~15:20) 10분마다 가격 감시: 현재가 ≤ 다음 트리거면 추가 매수 (하루 1단계)
- 15:05~15:20 하루 1회 판정: 현재가 + 확정 일봉으로 1차 진입 / 추가 매수 / 무장 후 S1~S3 매도 결정
- 매수: 기존 매수 신호 경로(PendingBuySignal → BuyOrderExecutor), strategy="rsi_ladder"
- 매도: 익절(S1~S3)은 텔레그램 알림 후 3분 유예, 취소 없으면 pending_sell QUEUED
  → StopLossManager._monitor_ladder_exit 가 정규장에 지정 수량 매도. 수동 매도는 바로 QUEUED
- 10초 루프: 체결(PositionBuyFill · SellOrder) 대조로 계획 상태 갱신
- 15:40 장후 요약 텔레그램
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.datetime_kst import now_kst
from utils.strategy_slots import parse_signal_meta
from utils.ladder_cash import (
    ALERT_DROP, CASH_DROPS, allocate_cash_buys, available_cash, can_resume_cash_wait,
    cash_scenario, cash_wait_plan,
)
from utils.ladder_confirmation import normalize_rules, step_rule
from utils.ladder_replan import projection, propose, revision
from utils.ladder_collapse import collapse_active, collapse_reason, collapse_state
from utils.rsi_ladder import (
    LadderStateConflictError,
    OPEN_STATUSES,
    SELL_CONFIRM_SEC,
    STRATEGY_KEY,
    auto_fills,
    buy_block_of,
    cancel_sell_hold,
    clear_buy_block,
    confirmation_cap,
    confirm_sell_hold,
    bars_with_today,
    evaluate_add_buy,
    evaluate_entry,
    evaluate_exit,
    evaluate_price_entry,
    evaluate_sell_ladder,
    is_stop_loss_rule,
    execution_avg_price,
    get_ladder_store,
    is_ladder_rule,
    is_no_cash_failure,
    judge_plan,
    is_take_profit,
    merge_profile,
    moving_averages,
    normalize_sell_ladder,
    plan_trigger,
    release_sell_hold,
    sell_ladder_rule,
    sell_rule_label,
    set_buy_block,
    step_budget,
    step_qty,
    tick_floor,
)

logger = logging.getLogger(__name__)

_LOOP_SEC = 10
JUDGE_HM = (15, 5)
JUDGE_END_HM = (15, 20)
SUMMARY_HM = (15, 40)
WATCH_START_HM = (9, 0)
WATCH_END_HM = JUDGE_END_HM
_WATCH_INTERVAL_SEC = 600
_CONFIRM_INTERVAL_SEC = 60
_DAILY_MAX_BARS = 400
_SNAPSHOT_TTL = 60.0
_BARS_TTL_SEC = 12 * 3600
_BAR_CACHE_PATH = Path(__file__).resolve().parents[1] / "logs" / "_ladder_daily_bars.json"
_WARM_COOLDOWN_SEC = 20.0
_QUOTE_REFRESH_SEC = 60.0
_BUY_PENDING_TIMEOUT_MIN = 30
_SELL_SENT_RETRY_MIN = 3
_EXEC_PX_INTERVAL_SEC = 30
_EXEC_PX_MAX_TRIES = 10
_FAILED_SIGNAL = ("FAILED", "EXPIRED", "CANCELLED")


def _hm(now: datetime) -> Tuple[int, int]:
    return (now.hour, now.minute)


def _won(v: Any) -> str:
    try:
        return f"{int(round(float(v))):,}"
    except (TypeError, ValueError):
        return "-"


def _utc_naive() -> datetime:
    return datetime.utcnow().replace(microsecond=0)


def _parse_iso(s: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None


async def _send_telegram(text: str) -> bool:
    try:
        from notifications.telegram_notifier import TelegramNotifier

        tg = TelegramNotifier()
        if not tg.is_configured():
            return False
        return await asyncio.to_thread(
            tg.send_message, text, "HTML", notification_key="rsi_ladder",
        )
    except Exception as e:
        logger.debug(f"[LADDER] 텔레그램 전송 실패: {e}")
        return False


def _log(msg: str, level: str = "info", stock_code: Optional[str] = None) -> None:
    try:
        from utils.auto_trade_activity_log import log_activity

        log_activity("SCANNER", msg, level, stock_code=stock_code, strategy=STRATEGY_KEY)
    except Exception:
        pass


def _load_settings():
    from core.models import get_auto_trade_settings_row, get_db

    for db in get_db():
        return get_auto_trade_settings_row(db)
    return None


def _account_mode() -> str:
    from core.config import get_account_mode

    return get_account_mode()


class LadderError(Exception):
    pass


def _require_entry_price(profile: Optional[Dict[str, Any]]) -> None:
    prof = merge_profile(profile or {})
    if prof["entry_mode"] == "price" and prof["entry_price"] <= 0:
        raise LadderError("가격 도달 진입은 매수 목표가를 입력하세요")
    if prof["add_rules"] is not None:
        try:
            profile["add_rules"] = normalize_rules(prof["add_rules"], prof["max_steps"] - 1)
        except ValueError as exc:
            raise LadderError(str(exc)) from exc


class RsiLadderScheduler:
    def __init__(self) -> None:
        self.is_running = False
        self._task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._fail_until = 0.0
        self._exec_px_after = 0.0
        self._watch_after = 0.0
        self._confirm_after = 0.0
        self._cash_alert_task: Optional[asyncio.Task] = None
        self._snap_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._bar_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._investor_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._bar_disk_loaded = False
        self._warm_inflight: set = set()
        self._warm_after = 0.0
        self._quote_after = 0.0
        self._quote_on = False
        self._tg_offset: Optional[int] = None
        self._tg_primed = False
        self._cash_cache: Tuple[float, Optional[int]] = (0.0, None)

    # ───────────────────────── lifecycle ─────────────────────────

    async def start_scheduler(self) -> None:
        if self.is_running:
            return
        self.is_running = True
        self._task = asyncio.create_task(self._loop())
        logger.info("🪜 [LADDER] 매수사다리 스케줄러 시작")

    async def stop_scheduler(self) -> None:
        self.is_running = False
        if self._cash_alert_task:
            self._cash_alert_task.cancel()
            await asyncio.gather(self._cash_alert_task, return_exceptions=True)
            self._cash_alert_task = None
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("🪜 [LADDER] 매수사다리 스케줄러 중지")

    async def _loop(self) -> None:
        while self.is_running:
            try:
                if time.time() >= self._fail_until:
                    if get_ladder_store().verify_disk_state():
                        await asyncio.sleep(_LOOP_SEC)
                        continue
                    await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._fail_until = time.time() + 120
                logger.warning(f"🪜 [LADDER] 스케줄러 오류, 2분 후 재시도: {e}")
            await asyncio.sleep(_LOOP_SEC)

    async def _tick(self) -> None:
        from utils.market_hours import is_krx_trading_day

        store = get_ladder_store()
        if not self.my_plans(open_only=True):
            return
        self.reconcile()
        await self._advance_sell_holds()
        await self._refine_fill_prices()
        now = now_kst()
        if store.enabled and is_krx_trading_day(now) and WATCH_START_HM <= _hm(now) < WATCH_END_HM:
            await self._resume_cash_waits()
        if not store.enabled or not is_krx_trading_day(now):
            return
        today = now.date().isoformat()
        last = store.data.get("last_judge") or {}
        if JUDGE_HM <= _hm(now) < JUDGE_END_HM and last.get("date") != today:
            await self.run_judge(trigger="15:05")
        if WATCH_START_HM <= _hm(now) < WATCH_END_HM and time.time() >= self._watch_after:
            self._watch_after = time.time() + _WATCH_INTERVAL_SEC
            self._confirm_after = time.time() + _CONFIRM_INTERVAL_SEC
            await self.run_price_watch()
            mode = _account_mode()
            if (self._alert_due(mode, today)
                    and (not self._cash_alert_task or self._cash_alert_task.done())):
                self._cash_alert_task = asyncio.create_task(self._check_cash_alert(mode, today))
        elif WATCH_START_HM <= _hm(now) < WATCH_END_HM and time.time() >= self._confirm_after:
            self._confirm_after = time.time() + _CONFIRM_INTERVAL_SEC
            if any(p.get("add_watch") for p in self.my_plans(open_only=True)):
                await self.run_price_watch(waiting_only=True)
        if SUMMARY_HM <= _hm(now) and store.data.get("last_summary") != today:
            store.data["last_summary"] = today
            store.save()
            await self._send_summary()

    # ───────────────────────── 추가매수 자금 점검 ─────────────────────────

    @staticmethod
    def _alert_due(mode: str, today: str) -> bool:
        store = get_ladder_store()
        pref = store.data.get("cash_alerts", {}).get(mode, {})
        return bool(store.enabled and pref.get("enabled") and pref.get("sent_date") != today)

    def set_cash_alert(self, enabled: bool, mode: str) -> dict:
        self._assert_state_consistent()
        if mode != _account_mode():
            raise LadderError("계좌 모드가 바뀌었습니다. 새로고침하세요.")
        store = get_ladder_store()
        pref = store.data.setdefault("cash_alerts", {}).setdefault(mode, {})
        pref["enabled"] = enabled
        store.add_event(None, "CASH_ALERT", f"{mode} 추가매수 현금 부족 알림 {'ON' if enabled else 'OFF'}")
        return {"enabled": enabled}

    async def _cash_balance(self, settings) -> Optional[int]:
        from api.kiwoom_api import kiwoom_api
        from utils.api_traffic_guard import APIPriority

        try:
            raw = await kiwoom_api.get_account_balance(priority=APIPriority.LOW, max_wait=3.0)
            # 만료 캐시 반환 시 API 내부에서 갱신 중이다. 기존 주문용 캐시는 무효화하지 않는다.
            if raw and raw.get("_stale"):
                await asyncio.sleep(2)
                raw = await kiwoom_api.get_account_balance(priority=APIPriority.LOW, max_wait=3.0)
            cash = available_cash(raw, settings)
            self._cash_cache = (time.time(), cash)
            return cash
        except Exception as exc:
            logger.warning("[LADDER] 현금 점검 잔고 조회 실패: %s", exc)
            return None

    async def _available_cash(self, *, max_age: float = 15.0) -> Optional[int]:
        cached_at, cached = self._cash_cache
        if cached_at and time.time() - cached_at <= max_age:
            return cached
        return await self._cash_balance(_load_settings())

    async def _resume_cash_waits(self) -> List[str]:
        """현금이 회복되면 no_cash 차단만 자동 해제. check_fill·붕괴·보류는 유지."""
        waiting = [p for p in self.my_plans(open_only=True) if cash_wait_plan(p)]
        if not waiting:
            return []
        cash = await self._available_cash()
        if cash is None:
            return []
        store = get_ladder_store()
        resumed: List[str] = []
        mine, _ = self._holdings()
        for plan in waiting:
            pos = mine.get(plan["code"]) or {}
            price = int(pos.get("current_price") or 0) or await self._price(plan["code"], allow_fetch=False)
            if not price:
                price = await self._price(plan["code"])
            if not can_resume_cash_wait(plan, cash, price):
                continue
            if not clear_buy_block(plan):
                continue
            plan["last_buy_date"] = None
            store.add_event(plan["id"], "BUY_UNBLOCK", "현금 회복 — 자동 매수 재개", save=False)
            self._snap_cache.pop(plan["id"], None)
            resumed.append(plan.get("name") or plan["code"])
        if resumed:
            store.save()
            await _send_telegram(
                "<b>[매수사다리 · 현금 회복]</b> "
                + html.escape(", ".join(resumed[:6]))
                + " 자동 매수를 다시 감시합니다."
            )
        return resumed

    async def _defer_cash_buy(self, plan: Dict[str, Any], *, step: int, price: int, cash: int) -> str:
        reason = f"매수 가능 금액 부족 (가능 {int(cash):,}원, 1주 {int(price):,}원)"
        first = set_buy_block(plan, kind="no_cash", reason=reason, step=step or None)
        if plan.get("fills"):
            plan["last_buy_date"] = now_kst().date().isoformat()
        store = get_ladder_store()
        if first:
            store.add_event(
                plan["id"], "BUY_BLOCK",
                f"{step or '?'}차 예수금 부족 — 자동 매수 중지: {reason}",
                save=False,
            )
            await _send_telegram(
                f"<b>[매수사다리 · 예수금 부족]</b> "
                f"{html.escape(plan.get('name') or '')} ({plan['code']})\n"
                f"{step or '?'}차 매수 보류 — 신호 없이 대기\n"
                f"{html.escape(reason)}\n"
                f"현금이 회복되면 자동으로 다시 감시합니다."
            )
        store.save()
        self._snap_cache.pop(plan["id"], None)
        return reason

    async def _submit_allocated_buys(self, pending: List[Dict[str, Any]]) -> None:
        if not pending:
            return
        cash = await self._available_cash()
        allocated = allocate_cash_buys(pending, cash)
        for row in allocated:
            plan = row["plan"]
            buy = row["buy"]
            price = int(row["price"])
            if not row.get("allocated"):
                msg = await self._defer_cash_buy(
                    plan, step=int(buy["step"]), price=price, cash=int(cash or 0),
                )
                row["result_row"]["buy_result"] = msg
                row["result_row"]["buy"] = None
                continue
            qty = int(row.get("alloc_qty") or buy["qty"])
            ok, msg = await self._submit_buy(
                plan, step=buy["step"], qty=qty, price=price,
                reason=row["reason"], extra=False, cap=buy.get("cap"),
            )
            row["result_row"]["buy_result"] = msg
            if not ok:
                row["result_row"]["buy"] = None
            self._snap_cache.pop(plan["id"], None)

    async def cash_check(self, *, alert: bool = False) -> dict:
        """주문 경로와 분리. 장중에는 유효한 캐시만, 장외에는 마지막 확정 종가만 쓴다."""
        from utils.market_hours import daily_bar_settled_date, is_krx_session

        self._assert_state_consistent()
        mode = _account_mode()
        settings = _load_settings()
        cash = await self._cash_balance(settings)
        if mode != _account_mode():
            raise LadderError("계좌 모드가 바뀌었습니다. 다시 조회하세요.")
        now = now_kst()
        live = is_krx_session(now)
        settled = None if live else daily_bar_settled_date(now)
        if not live and not settled and _hm(now) < WATCH_START_HM:
            settled = daily_bar_settled_date(now.replace(hour=7))
        plans = self.my_plans(open_only=True)
        mine, others = self._holdings()
        prices = {}
        for p in plans:
            if p["status"] != "ACTIVE":
                continue
            code = p["code"]
            if live:
                prices[code] = await self._price(code, allow_fetch=False)
            elif settled:
                bars, _ = self._bar_entry(code, now)
                if bars and bars[-1]["date"] == settled:
                    prices[code] = int(bars[-1]["close"])
        if live and not alert:
            self._schedule_quotes([c for c, px in prices.items() if not px], now, on_demand=True)
        # 감시 종료 뒤에는 다음 거래일의 1회 한도를 가정한다.
        after = _hm(now) >= WATCH_END_HM
        day = now.date() + timedelta(days=int(after))
        scenarios = [cash_scenario(plans, mine, others, prices, drop, day, cash)
                     for drop in ((ALERT_DROP,) if alert else CASH_DROPS)]
        return {"account_mode": mode, "as_of": now.isoformat(timespec="seconds"),
                "source": "장중 시세" if live else (f"{settled} 종가" if settled else "종가 확정 대기"),
                "next_day": after, "cash": cash, "scenarios": scenarios,
                "active": bool(get_ladder_store().enabled and getattr(settings, "is_enabled", False))}

    async def _check_cash_alert(self, mode: str, today: str) -> None:
        """10분 감시 직후 백그라운드에서 확인. 조회 실패·불완전한 합계는 알리지 않는다."""
        try:
            if not any(p["status"] == "ACTIVE" and not p.get("add_buy_paused")
                       and not collapse_active(p) for p in self.my_plans()):
                return
            data = await self.cash_check(alert=True)
            scenario = data["scenarios"][0]
            left = scenario["remaining"]
            now = now_kst()
            if (not data["active"] or data["account_mode"] != mode or not self._alert_due(mode, today)
                    or today != now.date().isoformat() or not WATCH_START_HM <= _hm(now) < WATCH_END_HM
                    or left is None or left >= 0):
                return
            targets = [r["name"] for r in scenario["rows"] if r["amount"]]
            text = (f"<b>[매수사다리 · 현금 부족 예상]</b>\n"
                    f"보유 종목 동시 −{ALERT_DROP}% 가정 · 추가매수 {len(targets)}건\n"
                    f"가용 {_won(data['cash'])}원 · 필요 {_won(scenario['total'])}원\n"
                    f"예상 부족 {_won(-left)}원 · {html.escape(', '.join(targets[:6]))}\n"
                    "기존 대기 주문·확인 매수 제외 · 사다리에서 확인하세요.")
            if await _send_telegram(text):
                store = get_ladder_store()
                store.data["cash_alerts"][mode]["sent_date"] = today
                store.save()
        except Exception as exc:
            logger.warning("[LADDER] 현금 알림 확인 실패: %s", exc)

    # ───────────────────────── 조회 ─────────────────────────

    @staticmethod
    def my_plans(*, open_only: bool = False) -> List[Dict[str, Any]]:
        mode = _account_mode()
        out = []
        for p in get_ladder_store().plans().values():
            if p.get("account_mode", mode) != mode:
                continue
            if open_only and p.get("status") not in OPEN_STATUSES:
                continue
            out.append(p)
        return out

    @staticmethod
    def _holdings() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
        """(code → 매수사다리 HOLDING 포지션, code → 타 전략 HOLDING strategy_key)."""
        from core.models import Position, get_db

        mode = _account_mode()
        mine: Dict[str, Dict[str, Any]] = {}
        others: Dict[str, str] = {}
        for db in get_db():
            for pos in db.query(Position).filter(Position.status == "HOLDING").all():
                if getattr(pos, "account_mode", None) not in (None, mode):
                    continue
                code = str(pos.stock_code or "").strip()
                sk = str(pos.strategy_key or "legacy").strip().lower()
                if sk == STRATEGY_KEY:
                    mine[code] = {
                        "id": int(pos.id),
                        "qty": int(pos.buy_quantity or 0),
                        "avg": int(pos.buy_price or 0),
                        "current_price": int(getattr(pos, "current_price", None) or 0),
                    }
                else:
                    others[code] = sk
            break
        return mine, others

    @staticmethod
    def _bars_are_fresh(fetched_at: float, bars: List[Dict[str, Any]], now: datetime) -> bool:
        """확정 일봉은 장중에 거의 안 변한다. 장마감 뒤에만 당일 봉이 들어갔는지 본다."""
        from utils.market_hours import is_krx_trading_day

        if not bars or time.time() - float(fetched_at) > _BARS_TTL_SEC:
            return False
        if is_krx_trading_day(now) and _hm(now) >= (15, 40):
            if bars[-1]["date"] < now.date():
                return False
        return True

    def _load_bar_disk(self) -> None:
        if self._bar_disk_loaded:
            return
        self._bar_disk_loaded = True
        if not _BAR_CACHE_PATH.exists():
            return
        try:
            from utils.rwm_bowl import normalize_daily_bars

            raw = json.loads(_BAR_CACHE_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"🪜 [LADDER] 일봉 캐시 읽기 실패: {e}")
            return
        if not isinstance(raw, dict):
            return
        for code, ent in raw.items():
            if not isinstance(ent, dict):
                continue
            try:
                fetched = float(ent.get("fetched_at") or 0)
            except (TypeError, ValueError):
                continue
            bars = normalize_daily_bars(ent.get("bars") or [])
            if bars:
                self._bar_cache[str(code)] = (fetched, bars)

    def _save_bar_disk(self) -> None:
        payload = {}
        for code, (fetched, bars) in self._bar_cache.items():
            payload[code] = {
                "fetched_at": fetched,
                "bars": [{**b, "date": b["date"].isoformat()} for b in bars],
            }
        try:
            _BAR_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = _BAR_CACHE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(_BAR_CACHE_PATH)
        except Exception as e:
            logger.warning(f"🪜 [LADDER] 일봉 캐시 저장 실패: {e}")

    def _bar_entry(self, code: str, now: datetime) -> Tuple[Optional[List[Dict[str, Any]]], bool]:
        self._load_bar_disk()
        ent = self._bar_cache.get(code)
        if not ent or not ent[1]:
            return None, False
        return ent[1], self._bars_are_fresh(ent[0], ent[1], now)

    def _schedule_warm(self, codes: List[str]) -> None:
        """화면 응답을 막지 않고 일봉을 뒤에서 받는다. 실패해도 바로 다시 치지 않는다."""
        pending = []
        for code in codes:
            if code and code not in self._warm_inflight and code not in pending:
                pending.append(code)
        if not pending or time.time() < self._warm_after:
            return
        self._warm_after = time.time() + _WARM_COOLDOWN_SEC
        self._warm_inflight.update(pending)

        async def _run() -> None:
            now = now_kst()
            try:
                from utils.market_hours import is_krx_session

                for code in pending:
                    try:
                        await self._bars(code, now, allow_fetch=True)
                        if is_krx_session(now):
                            await self._price(code, allow_fetch=True)
                    except Exception as e:
                        logger.warning(f"🪜 [LADDER] 화면용 시세 갱신 실패 {code}: {e}")
                    finally:
                        self._warm_inflight.discard(code)
                self._snap_cache.clear()
                if is_krx_session(now):
                    self._quote_after = time.time() + _QUOTE_REFRESH_SEC
            except Exception as e:
                logger.warning(f"🪜 [LADDER] 화면용 시세 갱신 실패: {e}")
                self._warm_inflight.difference_update(pending)

        try:
            asyncio.get_running_loop()
            self._warm_task = asyncio.create_task(_run())
        except RuntimeError:
            self._warm_inflight.difference_update(pending)

    def _schedule_quotes(self, codes: List[str], now: datetime, *, on_demand: bool = False) -> None:
        """장중 현재가만 뒤에서 갱신. 화면 요청은 캐시·보유 현재가로 바로 그린다."""
        from utils.market_hours import is_krx_session

        if not codes or not is_krx_session(now) or self._quote_on:
            return
        if time.time() < self._quote_after - (30 if on_demand else 0):
            return
        self._quote_after = time.time() + _QUOTE_REFRESH_SEC
        self._quote_on = True
        uniq = list(dict.fromkeys(codes))

        async def _run() -> None:
            try:
                for code in uniq:
                    await self._price(code, allow_fetch=True)
                self._snap_cache.clear()
            except Exception as e:
                logger.warning(f"🪜 [LADDER] 현재가 갱신 실패: {e}")
            finally:
                self._quote_on = False

        try:
            asyncio.get_running_loop()
            self._quote_task = asyncio.create_task(_run())
        except RuntimeError:
            self._quote_on = False

    async def _bars(self, code: str, now: datetime, *, allow_fetch: bool = True) -> List[Dict[str, Any]]:
        """확정 일봉. 화면 로딩(allow_fetch=False)은 저장된 봉만 쓰고, 없으면 빈 목록."""
        cached, fresh = self._bar_entry(code, now)
        if fresh:
            return cached or []
        if not allow_fetch:
            return cached or []
        from api.kiwoom_api import kiwoom_api
        from utils.rwm_bowl import drop_unconfirmed_daily, normalize_daily_bars

        raw = await kiwoom_api.get_stock_chart_data(
            code, "1D", max_bars=_DAILY_MAX_BARS, allow_off_hours=True,
        )
        bars = drop_unconfirmed_daily(normalize_daily_bars(raw or []), now.replace(tzinfo=None))
        if not bars:
            return cached or []
        self._bar_cache[code] = (time.time(), bars)
        self._save_bar_disk()
        return bars

    async def _price(self, code: str, *, allow_fetch: bool = True) -> Optional[int]:
        from api.kiwoom_api import kiwoom_api

        try:
            hit = kiwoom_api.peek_cached_price(code)
            if hit:
                return hit
            if not allow_fetch:
                return None
            px = await kiwoom_api.get_current_price(code, allow_off_hours=True)
            return int(px) if px else None
        except Exception:
            return None

    async def _market_inputs(self, code: str, now: datetime, *, allow_fetch: bool = True):
        """(현재가, 판정용 일봉, 주봉용 확정 일봉, 현재가가 장중 시세인지).

        휴장에는 마지막 확정 종가를 쓰고 시세 API는 호출하지 않는다.
        당일 임시봉은 거래일에만 붙인다.
        """
        from utils.market_hours import is_krx_session, is_krx_trading_day

        confirmed = await self._bars(code, now, allow_fetch=allow_fetch)
        price = None
        price_live = False
        if is_krx_session(now):
            price = await self._price(code, allow_fetch=allow_fetch)
            price_live = bool(price)
        if not price and confirmed:
            price = int(confirmed[-1]["close"])
        today = now.date()
        use_today = bool(price) and is_krx_trading_day(now) and _hm(now) >= (9, 0)
        if use_today:
            bars = bars_with_today(confirmed, today, price)
        else:
            bars = [b for b in confirmed if b["date"] <= today]
        weekly = [b for b in confirmed if b["date"] < today] or list(confirmed)
        return price, bars, weekly, price_live

    async def _confirmed_bars(self, code: str, now: datetime) -> List[Dict[str, Any]]:
        from utils.market_hours import last_confirmed_daily_date

        settled = last_confirmed_daily_date(now)
        bars = await self._bars(code, now)
        return [b for b in bars if settled is None or b["date"] <= settled]

    async def _investor_rows(self, code: str) -> List[Dict[str, Any]]:
        cached = self._investor_cache.get(code)
        if cached and time.time() - cached[0] < 600:
            return cached[1]
        from api.kiwoom_api import kiwoom_api

        try:
            data = await kiwoom_api.get_stock_institution_foreign_history(code, days=5)
        except Exception as exc:
            logger.warning("[LADDER] %s 수급 조회 실패: %s", code, exc)
            return cached[1] if cached else []
        if not (isinstance(data, dict) and data.get("success")):
            return cached[1] if cached else []
        rows = data.get("rows", [])
        self._investor_cache[code] = (time.time(), rows)
        return rows

    def _clear_trend_collapse(self, plan: Dict[str, Any]) -> None:
        """보유가 끝나거나 감시 대상이 아니면 보류만 지우고 회복 알림은 보내지 않는다."""
        if not collapse_active(plan) and plan.get("trend_collapse") is None:
            return
        plan["trend_collapse"] = None
        get_ladder_store().save()
        self._snap_cache.pop(plan["id"], None)

    async def _collapse_snapshot(self, plan: Dict[str, Any], now: datetime, hold: int):
        """보유 계획의 추세 붕괴 상태. 일봉이 부족하면 이전 상태를 유지한다."""
        if plan.get("status") not in ("ACTIVE", "FULL") or hold <= 0:
            return None
        try:
            bars = await self._confirmed_bars(plan["code"], now)
            return collapse_state(bars, await self._investor_rows(plan["code"]),
                                  plan.get("trend_collapse"), now)
        except Exception as exc:
            logger.warning("[LADDER] %s 추세 붕괴 확인 실패: %s", plan.get("code"), exc)
            return plan.get("trend_collapse")

    async def _refresh_trend_collapse(self, plan: Dict[str, Any], now: datetime, hold: int) -> None:
        if plan.get("status") not in ("ACTIVE", "FULL") or hold <= 0:
            self._clear_trend_collapse(plan)
            return
        collapse = await self._collapse_snapshot(plan, now, hold)
        prev = plan.get("trend_collapse") if isinstance(plan.get("trend_collapse"), dict) else None
        prev_hits = list((prev or {}).get("hits") or [])
        new_hits = list((collapse or {}).get("hits") or [])
        store = get_ladder_store()
        if bool(prev) == bool(collapse) and prev_hits == new_hits:
            if collapse and collapse != prev:
                plan["trend_collapse"] = collapse
                store.save()
            elif collapse:
                plan["trend_collapse"] = collapse
            return
        name = html.escape(plan.get("name") or plan["code"])
        code = plan["code"]
        if collapse:
            plan["trend_collapse"] = collapse
            plan.pop("add_watch", None)
            reason = " · ".join(new_hits)
            store.add_event(plan["id"], "TREND_COLLAPSE", f"추세 붕괴 · 추가매수 보류 · {reason}")
            _log(f"매수사다리 {plan.get('name') or code} 추세 붕괴 · 추가매수 보류: {reason}",
                 "warn", stock_code=code)
            await _send_telegram(
                f"<b>[매수사다리 · 추세 붕괴]</b> {name} ({code})\n"
                f"추가매수 보류 · 매도 감시 유지\n해당: {html.escape(reason)}"
            )
        else:
            plan["trend_collapse"] = None
            store.add_event(plan["id"], "TREND_RECOVER", "추세 붕괴 해제 · 추가매수 감시 재개")
            _log(f"매수사다리 {plan.get('name') or code} 추세 붕괴 해제", stock_code=code)
            await _send_telegram(
                f"<b>[매수사다리 · 추세 회복]</b> {name} ({code})\n"
                "추가매수 보류 해제 · 다음 감시부터 조건 충족 시 주문할 수 있습니다."
            )
        self._snap_cache.pop(plan["id"], None)

    @staticmethod
    async def resolve_name(code: str) -> str:
        try:
            from managers.rwm_bowl_scheduler import rwm_bowl_scheduler

            return await rwm_bowl_scheduler.resolve_name(code)
        except Exception:
            return ""

    # ───────────────────────── 판정 ─────────────────────────

    async def run_judge(self, *, trigger: str = "manual", dry_run: bool = False) -> Dict[str, Any]:
        self._assert_state_consistent()
        async with self._lock:
            return await self._run_judge(trigger, dry_run)

    def _persist_watch(self, plan: dict, result: dict) -> None:
        if "add_watch" not in result or plan.get("add_watch") == result["add_watch"]:
            return
        store = get_ladder_store()
        old = plan.get("add_watch")
        watch = result["add_watch"]
        if not watch:
            plan.pop("add_watch", None)
            store.add_event(plan["id"], "ADD_RESET", "확인 매수 상한 초과 · 기준가 재도달 대기")
        elif not old:
            plan["add_watch"] = watch
            store.add_event(plan["id"], "ADD_WAIT", f"{watch['step']}차 확인 시작 · {watch['note']}")
        else:
            plan["add_watch"] = watch
            store.save()
        self._snap_cache.pop(plan["id"], None)

    async def run_price_watch(self, *, waiting_only: bool = False) -> List[Dict[str, Any]]:
        """기본 10분, 기준가 도달 후 확인 대기 중인 종목만 1분. 같은 시세로 매도 우선."""
        self._assert_state_consistent()
        async with self._lock:
            await self._resume_cash_waits()
            now = now_kst()
            today = now.date()
            results: List[Dict[str, Any]] = []
            pending_buys: List[Dict[str, Any]] = []
            mine, _ = self._holdings()
            for plan in self.my_plans(open_only=True):
                if waiting_only and not plan.get("add_watch"):
                    continue
                pos = mine.get(plan["code"]) or {}
                hold = int(pos.get("qty") or 0)
                if hold and plan.get("status") in ("ACTIVE", "FULL"):
                    await self._refresh_trend_collapse(plan, now, hold)
                elif collapse_active(plan):
                    self._clear_trend_collapse(plan)
                if plan.get("pending_buy") or plan.get("pending_sell"):
                    continue
                if plan.get("status") in ("ACTIVE", "FULL") and not hold:
                    continue
                price = None
                if (pos.get("qty") and plan.get("status") in ("ACTIVE", "FULL", "EXITING")
                        and normalize_sell_ladder(plan.get("sell_ladder"))["enabled"]):
                    price = await self._price(plan["code"])
                    if price:
                        hold = int(pos["qty"])
                        avg = float(pos.get("avg") or 0)
                        ex = evaluate_sell_ladder(
                            plan, price=price, hold=hold, ma={}, avg=avg, price_only=True)
                        changed = (
                            (ex.get("arm_flags") or {}) != (plan.get("sell_arm_flags") or {})
                            or round(ex.get("peak_pct") or 0, 2) != round(float(plan.get("peak_pnl_pct") or 0), 2)
                            or (ex.get("armed") and not plan.get("armed"))
                        )
                        plan.update(
                            sell_arm_flags=ex.get("arm_flags") or {},
                            peak_pnl_pct=round(ex.get("peak_pct") or 0, 2),
                            base_qty=ex["base_qty"],
                        )
                        if ex.get("armed"):
                            plan["armed"] = True
                        if ex["sells"]:
                            rules = [s["rule"] for s in ex["sells"]]
                            plan["sell_flags"] = ex["flags"]
                            before = plan.get("status")
                            self._queue_sell(plan, rules, sum(s["qty"] for s in ex["sells"]), price, hold,
                                             grace=is_take_profit(rules), status_before=before)
                            plan["status"] = "EXITING"
                            get_ladder_store().save()
                            self._snap_cache.pop(plan["id"], None)
                            results.append({"plan_id": plan["id"], "code": plan["code"], "price": price,
                                            "sells": ex["sells"]})
                            continue
                        if changed:
                            get_ladder_store().save()
                price_entry = (
                    plan.get("status") == "RSI_WAIT"
                    and merge_profile(plan.get("profile"))["entry_mode"] == "price"
                )
                if plan.get("status") != "ACTIVE" and not price_entry:
                    continue
                price = price or await self._price(plan["code"])
                if not price:
                    continue
                if price_entry:
                    pe = evaluate_price_entry(plan, price=price)
                    add = {"trigger": pe["target"], "buy": pe["buy"]}
                else:
                    rule = step_rule(plan, len(auto_fills(plan)) + 1)
                    bars = []
                    if rule["mode"] != "instant":
                        if (not pos.get("qty") or plan.get("add_buy_paused") or buy_block_of(plan)
                                or collapse_active(plan)):
                            continue
                        if rule["mode"] != "rebound" and (plan.get("add_watch") or price <= (plan_trigger(plan) or 0)):
                            try:
                                bars = await self._bars(plan["code"], now)
                            except Exception as exc:
                                logger.warning("[LADDER] %s 확인 일봉 조회 실패: %s", plan["code"], exc)
                        # 시세 API가 제한 시 반환하는 만료 캐시는 돌파로 인정하지 않는다.
                        if await self._price(plan["code"], allow_fetch=False) != price:
                            continue
                    add = evaluate_add_buy(plan, price=price, today=today, bars=bars)
                    self._persist_watch(plan, add)
                row = {"plan_id": plan["id"], "code": plan["code"], "price": price,
                       "trigger": add["trigger"], "buy": add["buy"], "notes": add.get("notes", [])}
                if add["buy"]:
                    pending_buys.append({
                        "plan": plan, "buy": add["buy"], "price": price,
                        "trigger": add["trigger"], "step": add["buy"]["step"],
                        "qty": add["buy"]["qty"], "created_at": plan.get("created_at"),
                        "code": plan["code"], "reason": f"[장중 감시] {add['buy']['reason']}",
                        "result_row": row,
                    })
                results.append(row)
            await self._submit_allocated_buys(pending_buys)
            return results

    async def _run_judge(self, trigger: str, dry_run: bool) -> Dict[str, Any]:
        store = get_ladder_store()
        now = now_kst()
        today = now.date()
        if not dry_run:
            self.reconcile()
            await self._resume_cash_waits()
        mine, _ = self._holdings()
        results: List[Dict[str, Any]] = []
        pending_buys: List[Dict[str, Any]] = []
        for plan in self.my_plans(open_only=True):
            code = plan["code"]
            try:
                price, bars, weekly, _live = await self._market_inputs(code, now)
            except Exception as e:
                results.append({"plan_id": plan["id"], "code": code, "error": f"시세 조회 실패: {e}"})
                continue
            if not price or len(bars) < 61:
                results.append({"plan_id": plan["id"], "code": code, "error": "일봉 부족 또는 현재가 없음"})
                continue
            pos = mine.get(code) or {}
            hold, avg = int(pos.get("qty") or 0), float(pos.get("avg") or 0)
            judge_src = plan
            if dry_run:
                judge_src = {**plan, "trend_collapse": await self._collapse_snapshot(plan, now, hold)}
            else:
                await self._refresh_trend_collapse(plan, now, hold)
            res = judge_plan(judge_src, price=price, bars=bars, weekly_bars=weekly, hold=hold, avg=avg, today=today)
            if "add_watch" in res and (not hold or not _live or await self._price(code, allow_fetch=False) != price):
                res.pop("add_watch")
                res["buy"] = None
                res["notes"] = ["확인 매수 대기 · 보유 또는 실시간 시세 확인 필요"]
            row = {
                "plan_id": plan["id"], "code": code, "name": plan.get("name"), "price": price,
                "buy": res["buy"], "sells": res["sells"], "trigger": res["trigger"], "notes": res["notes"],
                "entry_ok": (res["entry"] or {}).get("ok"),
            }
            results.append(row)
            if dry_run:
                continue
            self._persist_watch(plan, res)
            plan["last_judge"] = {
                "at": now.isoformat(timespec="seconds"), "price": price, "trigger": res["trigger"],
                "entry": res["entry"], "ma": res["ma"],
                "actions": ([] if res["sells"] or not res["buy"] else [f"BUY {res['buy']['step']}차"])
                + [f"SELL {s['rule']}" for s in res["sells"]],
            }
            ex = res["exit"]
            if ex:
                if ex["armed"] and not plan.get("armed"):
                    store.add_event(plan["id"], "ARM", f"익절 무장 — 최고 수익률 {ex['peak_pct']:.1f}%", save=False)
                plan.update(armed=ex["armed"], peak_pnl_pct=round(ex["peak_pct"], 2), base_qty=ex["base_qty"])
                if "arm_flags" in ex:
                    plan["sell_arm_flags"] = ex.get("arm_flags") or {}
            if res["sells"] and plan.get("pending_sell"):
                row["notes"].append("이전 매도 대기 중 — 매도 판정 보류")
            elif res["sells"]:
                plan["sell_flags"] = ex["flags"]
                rules = [s["rule"] for s in res["sells"]]
                before = plan.get("status")
                self._queue_sell(plan, rules, sum(s["qty"] for s in res["sells"]), price, hold,
                                 grace=is_take_profit(rules), status_before=before)
                if is_take_profit(rules):
                    plan["status"] = "EXITING"
            elif res["buy"]:
                pending_buys.append({
                    "plan": plan, "buy": res["buy"], "price": price,
                    "trigger": res["trigger"], "step": res["buy"]["step"],
                    "qty": res["buy"]["qty"], "created_at": plan.get("created_at"),
                    "code": plan["code"], "reason": res["buy"]["reason"],
                    "result_row": row,
                })
        if not dry_run:
            await self._submit_allocated_buys(pending_buys)
            store.data["last_judge"] = {"date": today.isoformat(), "at": now.isoformat(timespec="seconds"),
                                        "trigger": trigger, "count": len(results)}
            store.add_event(None, "JUDGE", f"{trigger} 판정 — {len(results)}개 계획")
            self._snap_cache.clear()
        return {"trigger": trigger, "dry_run": dry_run, "results": results}

    # ───────────────────────── 매수 · 매도 ─────────────────────────

    async def _submit_buy(self, plan: Dict[str, Any], *, step: int, qty: int, price: int, reason: str,
                          extra: bool, cap: Optional[int] = None) -> Tuple[bool, str]:
        from managers.auto_trade_scanner import AUTO_TRADE_CONDITION_ID
        from managers.signal_manager import SignalType, signal_manager

        store = get_ladder_store()
        code, name = plan["code"], plan.get("name") or plan["code"]
        settings = _load_settings()
        fail = ""
        mine, others = self._holdings()
        block = buy_block_of(plan)
        if not settings or not getattr(settings, "is_enabled", False):
            fail = "자동매매 OFF — 주문 불가"
        elif not store.enabled:
            fail = "매수사다리 자동 감시 OFF — 주문 불가"
        elif block and (not extra or block["kind"] == "check_fill"):
            fail = f"매수 차단({block.get('kind')}): {block.get('reason') or '자동매수 중지'}"
        elif collapse_active(plan) and not extra:
            fail = collapse_reason(plan, detail=False)
        elif code in others:
            fail = f"다른 전략({others[code]})이 보유 중 — 매수사다리 주문 불가"
        elif plan.get("pending_buy"):
            fail = "이전 매수 체결 대기 중"
        elif cap is not None and (price > cap or code not in mine or plan.get("pending_sell")
                                  or plan.get("status") != "ACTIVE" or plan.get("add_buy_paused")):
            fail = "확인 매수 상한 또는 보유 상태 변경"
        elif qty <= 0:
            fail = "수량 0"
        elif not extra:
            cash = await self._available_cash()
            if cash is not None and int(price) > 0 and int(cash) < int(price):
                fail = await self._defer_cash_buy(plan, step=step, price=int(price), cash=int(cash))
                return False, fail
            if cash is not None and int(price) > 0:
                qty = min(int(qty), int(cash) // int(price))
                if qty <= 0:
                    fail = await self._defer_cash_buy(plan, step=step, price=int(price), cash=int(cash))
                    return False, fail
        if fail:
            # 이미 예수금 부족으로 막힌 상태면 이벤트·텔레그램 스팸 방지
            if block and not extra and str(block.get("kind")) == "no_cash":
                _log(f"매수사다리 {name} {step}차 스킵: {fail}", "warn", stock_code=code)
                return False, fail
            store.add_event(plan["id"], "BUY_FAIL", f"{step}차 매수 실패: {fail}")
            _log(f"매수사다리 {name} {step}차 매수 실패: {fail}", "warn", stock_code=code)
            return False, fail

        is_add = code in mine
        meta = {
            "strategy": STRATEGY_KEY,
            "source": STRATEGY_KEY,
            "current_price": int(price),
            "suggested_qty": int(qty),
            "is_add_buy": is_add,
            "entry_leg": int(step) if step > 0 else len(plan.get("fills") or []) + 1,
            "ladder_plan_id": plan["id"],
            "ladder_extra": bool(extra),
            "reason": reason,
            "order_ready": True,
        }
        if cap is not None:
            meta["ladder_fok_limit"] = min(cap, tick_floor(step_budget(plan, step) // qty))
            meta["ladder_confirm_date"] = now_kst().date().isoformat()
            meta["ladder_confirm_utc"] = _utc_naive().isoformat()
        ok, msg = await signal_manager.create_signal_detail(
            condition_id=AUTO_TRADE_CONDITION_ID,
            stock_code=code,
            stock_name=name,
            signal_type=SignalType.STRATEGY,
            additional_data=meta,
        )
        label = "수동 추가" if extra else f"{step}차"
        if not ok:
            store.add_event(plan["id"], "BUY_FAIL", f"{label} 매수 신호 실패: {msg}")
            _log(f"매수사다리 {name} {label} 신호 실패: {msg}", "warn", stock_code=code)
            return False, msg
        plan.pop("add_watch", None)
        plan["pending_buy"] = {
            "step": int(step), "qty": int(qty), "price": int(price), "extra": bool(extra),
            "created_utc": _utc_naive().isoformat(), "created_at": now_kst().isoformat(timespec="seconds"),
            "reason": reason,
        }
        if cap is not None:
            plan["pending_buy"]["fok_limit"] = meta["ladder_fok_limit"]
            plan["pending_buy"]["created_utc"] = meta["ladder_confirm_utc"]
        plan["last_buy_date"] = now_kst().date().isoformat()
        store.add_event(plan["id"], "BUY_SIGNAL", f"{label} 매수 신호 {qty}주 @ {_won(price)} — {reason}")
        _log(f"매수사다리 {name} {label} 매수 신호 {qty}주 @ {_won(price)}", stock_code=code)
        await _send_telegram(
            f"<b>[매수사다리 · {label} 매수]</b> {html.escape(name)} ({code}) {qty}주 @ {_won(price)}\n{html.escape(reason)}"
        )
        return True, msg

    def _queue_sell(self, plan: Dict[str, Any], rules: List[str], qty: int, price: int, hold: int, *,
                    grace: bool = False, status_before: Optional[str] = None) -> None:
        store = get_ladder_store()
        now = now_kst()
        pending: Dict[str, Any] = {
            "rules": rules, "qty": int(qty), "price": int(price), "hold": int(hold),
            "status": "HOLD" if grace else "QUEUED",
            "created_at": now.isoformat(timespec="seconds"),
        }
        if grace:
            pending["execute_at"] = (now + timedelta(seconds=SELL_CONFIRM_SEC)).isoformat(timespec="seconds")
            pending["status_before"] = status_before
        plan.pop("add_watch", None)
        plan["pending_sell"] = pending
        labels = " + ".join(sell_rule_label(r) for r in rules)
        if grace:
            store.add_event(plan["id"], "SELL_HOLD",
                            f"익절 유예 {SELL_CONFIRM_SEC // 60}분 — {qty}주 / 보유 {hold}주 — {labels}")
            _log(f"매수사다리 {plan.get('name')} 익절 유예 {qty}주 — {labels}", stock_code=plan["code"])
            asyncio.create_task(self._notify_sell_hold(plan))
            return
        store.add_event(plan["id"], "SELL_QUEUED", f"매도 대기 {qty}주 / 보유 {hold}주 — {labels}")
        _log(f"매수사다리 {plan.get('name')} 매도 대기 {qty}주 — {labels}", stock_code=plan["code"])
        asyncio.create_task(_send_telegram(
            f"<b>[매수사다리 · 매도]</b> {html.escape(plan.get('name') or '')} ({plan['code']}) "
            f"{qty}주 / 보유 {hold}주 @ {_won(price)}\n{html.escape(labels)}"
        ))

    async def _notify_sell_hold(self, plan: Dict[str, Any]) -> None:
        ps = plan.get("pending_sell") or {}
        if ps.get("status") != "HOLD":
            return
        rules = list(ps.get("rules") or [])
        labels = " + ".join(sell_rule_label(r) for r in rules)
        name = html.escape(plan.get("name") or "")
        text = (
            f"<b>[매수사다리 · 익절 확인]</b> {name} ({plan['code']})\n"
            f"{html.escape(labels)}\n"
            f"{int(ps.get('qty') or 0)}주 / 보유 {int(ps.get('hold') or 0)}주 @ {_won(ps.get('price'))}\n"
            f"{SELL_CONFIRM_SEC // 60}분 안에 취소하지 않으면 익절합니다."
        )
        markup = {"inline_keyboard": [[
            {"text": "이번 익절 취소", "callback_data": f"ld:{plan['id']}:no"},
            {"text": "바로 익절", "callback_data": f"ld:{plan['id']}:go"},
        ]]}
        try:
            from notifications.telegram_notifier import TelegramNotifier

            tg = TelegramNotifier()
            if not tg.is_configured():
                return
            mid = await asyncio.to_thread(
                tg.send_message_id,
                text,
                "HTML",
                markup,
                notification_key="rsi_ladder",
            )
        except Exception as e:
            logger.debug(f"[LADDER] 익절 확인 알림 실패: {e}")
            return
        if not mid:
            return
        current = plan.get("pending_sell") or {}
        if current.get("status") == "HOLD" and current.get("created_at") == ps.get("created_at"):
            current["tg_message_id"] = int(mid)
            get_ladder_store().save()

    async def _advance_sell_holds(self) -> None:
        """유예가 끝난 익절은 주문 대기로 넘기고, 텔레그램 버튼 응답을 반영한다."""
        try:
            released = self._release_due_holds()
            await self._poll_sell_decisions()
        except Exception as e:
            logger.debug(f"[LADDER] 익절 유예 처리 실패: {e}")
            return
        for plan in released:
            ps = plan.get("pending_sell") or {}
            labels = " + ".join(sell_rule_label(r) for r in (ps.get("rules") or []))
            await _send_telegram(
                f"<b>[매수사다리 · 익절 진행]</b> {html.escape(plan.get('name') or '')} ({plan['code']})\n"
                f"응답 없음 — {int(ps.get('qty') or 0)}주 익절합니다.\n{html.escape(labels)}"
            )

    def _release_due_holds(self) -> List[Dict[str, Any]]:
        store = get_ladder_store()
        now = now_kst()
        released: List[Dict[str, Any]] = []
        changed = False
        with store.lock:
            for plan in self.my_plans(open_only=True):
                if not release_sell_hold(plan, now):
                    continue
                ps = plan.get("pending_sell") or {}
                labels = " + ".join(sell_rule_label(r) for r in (ps.get("rules") or []))
                store.add_event(plan["id"], "SELL_QUEUED",
                                f"유예 종료 — 익절 {int(ps.get('qty') or 0)}주 — {labels}", save=False)
                _log(f"매수사다리 {plan.get('name')} 유예 종료, 익절 진행", stock_code=plan["code"])
                released.append(plan)
                changed = True
            if changed:
                store.save()
        return released

    def decide_sell(self, plan_id: str, action: str) -> Dict[str, Any]:
        """유예 중 익절을 바로 실행하거나 취소한다. action: go | cancel"""
        store = get_ladder_store()
        act = (action or "").strip().lower()
        with store.lock:
            plan = self._get_plan(plan_id)
            ps = dict(plan.get("pending_sell") or {})
            if act == "cancel":
                if not cancel_sell_hold(plan):
                    raise LadderError("취소할 익절 유예가 없습니다")
                labels = " + ".join(sell_rule_label(r) for r in (ps.get("rules") or []))
                store.add_event(plan["id"], "SELL_CANCEL", f"익절 취소 — {labels}")
                result = {"action": "cancel", "plan_id": plan_id}
            elif act == "go":
                if not confirm_sell_hold(plan):
                    raise LadderError("바로 진행할 익절 유예가 없습니다")
                labels = " + ".join(sell_rule_label(r) for r in (ps.get("rules") or []))
                store.add_event(plan["id"], "SELL_QUEUED", f"바로 익절 {int(ps.get('qty') or 0)}주 — {labels}")
                result = {"action": "go", "plan_id": plan_id, "qty": int(ps.get("qty") or 0)}
            else:
                raise LadderError("알 수 없는 익절 결정")
        _log(
            f"매수사다리 {plan.get('name')} " + ("익절 취소" if act == "cancel" else "바로 익절") + f" — {labels}",
            stock_code=plan["code"],
        )
        self._clear_sell_buttons(ps)
        if act == "cancel":
            asyncio.create_task(_send_telegram(
                f"<b>[매수사다리 · 익절 취소]</b> {html.escape(plan.get('name') or '')} ({plan['code']})\n"
                f"이번 익절을 건너뜁니다.\n{html.escape(labels)}"
            ))
        else:
            asyncio.create_task(_send_telegram(
                f"<b>[매수사다리 · 바로 익절]</b> {html.escape(plan.get('name') or '')} ({plan['code']})\n"
                f"{int(ps.get('qty') or 0)}주 익절합니다.\n{html.escape(labels)}"
            ))
        return result

    @staticmethod
    def _clear_sell_buttons(pending: Dict[str, Any]) -> None:
        mid = pending.get("tg_message_id")
        if not mid:
            return
        try:
            from notifications.telegram_notifier import TelegramNotifier

            TelegramNotifier().clear_reply_markup(int(mid))
        except Exception:
            pass

    async def _poll_sell_decisions(self) -> None:
        if not any((p.get("pending_sell") or {}).get("status") == "HOLD" for p in self.my_plans(open_only=True)):
            return
        try:
            from core.config import Config
            from notifications.telegram_notifier import TelegramNotifier

            tg = TelegramNotifier()
            if not tg.is_configured():
                return
            store = get_ladder_store()
            saved = store.data.get("tg_update_offset")
            if not self._tg_primed and self._tg_offset is None:
                if saved == "ready":
                    self._tg_primed = True
                elif saved not in (None, ""):
                    self._tg_offset = int(saved)
                    self._tg_primed = True
            updates = await asyncio.to_thread(tg.get_updates, self._tg_offset)
        except Exception as e:
            logger.debug(f"[LADDER] 텔레그램 버튼 조회 실패: {e}")
            return
        store = get_ladder_store()
        if not self._tg_primed:
            self._tg_primed = True
            if updates:
                self._tg_offset = max(int(u.get("update_id") or 0) for u in updates) + 1
            store.data["tg_update_offset"] = self._tg_offset if self._tg_offset else "ready"
            store.save()
            return
        if not updates:
            return
        chat = str(Config.TELEGRAM_CHAT_ID or "")
        for upd in updates:
            uid = int(upd.get("update_id") or 0)
            if uid:
                self._tg_offset = uid + 1
            cq = upd.get("callback_query") or {}
            data = str(cq.get("data") or "")
            msg = cq.get("message") or {}
            from_chat = str((msg.get("chat") or {}).get("id") or "")
            parts = data.split(":")
            if from_chat != chat or len(parts) != 3 or parts[0] != "ld" or parts[2] not in ("go", "no"):
                if cq.get("id"):
                    await asyncio.to_thread(tg.answer_callback, cq["id"], "처리할 수 없는 버튼입니다")
                continue
            action = "cancel" if parts[2] == "no" else "go"
            try:
                self.decide_sell(parts[1], action)
                note = "이번 익절을 취소했습니다" if action == "cancel" else "바로 익절합니다"
            except LadderError:
                note = "이미 처리된 익절입니다"
            if cq.get("id"):
                await asyncio.to_thread(tg.answer_callback, cq["id"], note)
        store.data["tg_update_offset"] = self._tg_offset
        store.save()

    # ───────────────────────── 체결 대조 ─────────────────────────

    def reconcile(self) -> Optional[Dict[str, Dict[str, Any]]]:
        """PositionBuyFill · SellOrder · Position 으로 계획 상태 갱신 (동기 DB, 가벼움)."""
        from core.models import PendingBuySignal, Position, PositionBuyFill, SellOrder, get_db

        store = get_ladder_store()
        plans = self.my_plans(open_only=True)
        if not plans:
            return None
        mine, _ = self._holdings()
        changed = False
        notes: List[str] = []
        for db in get_db():
            for plan in plans:
                code = plan["code"]
                pb = plan.get("pending_buy")
                if pb:
                    created = _parse_iso(pb.get("created_utc")) or _utc_naive()
                    used = {f.get("fill_id") for f in plan.get("fills") or []}
                    since = created if pb.get("fok_limit") else created - timedelta(seconds=5)
                    candidates = (
                        db.query(PositionBuyFill)
                        .filter(PositionBuyFill.stock_code == code,
                                PositionBuyFill.filled_at >= since)
                        .order_by(PositionBuyFill.id.asc())
                        .all()
                    )
                    candidates = [f for f in candidates if f.id not in used]
                    sig = None
                    if pb.get("fok_limit") or not candidates:
                        signal_date = date.fromisoformat(pb["created_at"][:10]) if pb.get("fok_limit") else now_kst().date()
                        sig = (
                            db.query(PendingBuySignal)
                            .filter(PendingBuySignal.stock_code == code,
                                    PendingBuySignal.detected_date == signal_date)
                            .order_by(PendingBuySignal.id.desc()).first()
                        )
                    if pb.get("fok_limit"):
                        # 같은 종목의 다른 전략/차수 체결을 이 주문으로 인식하지 않는다.
                        meta = parse_signal_meta(sig)
                        if (meta.get("ladder_plan_id") != plan["id"]
                                or meta.get("ladder_confirm_utc") != pb["created_utc"]):
                            sig = None
                        candidates = [f for f in candidates if sig and f.signal_id == sig.id and f.order_id
                                      and f.fill_type == "ADD" and 0 < f.quantity <= pb["qty"]
                                      and 0 < f.price <= pb["fok_limit"]]
                    fill = next(iter(candidates), None)
                    if fill is not None:
                        self._apply_fill(plan, pb, fill, notes)
                        changed = True
                    else:
                        age_min = (_utc_naive() - created).total_seconds() / 60.0
                        if sig is not None and sig.status in _FAILED_SIGNAL and age_min > 0.3:
                            reason = sig.failure_reason or sig.status
                            plan["pending_buy"] = None
                            step_n = int(pb.get("step") or 0)
                            if is_no_cash_failure(reason):
                                # 예수금 부족: 당일 재시도·알림 루프 금지
                                if not pb.get("extra"):
                                    plan["last_buy_date"] = now_kst().date().isoformat()
                                first = set_buy_block(
                                    plan, kind="no_cash", reason=str(reason), step=step_n or None,
                                )
                                store.add_event(
                                    plan["id"], "BUY_BLOCK",
                                    f"{step_n or '?'}차 예수금 부족 — 자동 매수 중지: {reason}",
                                    save=False,
                                )
                                notes.append(f"{plan.get('name')} 예수금 부족으로 매수 중지")
                                if first:
                                    asyncio.create_task(_send_telegram(
                                        f"<b>[매수사다리 · 예수금 부족]</b> "
                                        f"{html.escape(plan.get('name') or '')} ({plan['code']})\n"
                                        f"{step_n or '?'}차 매수 실패 — 자동 재시도 중지\n"
                                        f"{html.escape(str(reason))}\n"
                                        f"예수금 확보 후 [매수차단 해제] 또는 재개하세요."
                                    ))
                            elif pb.get("fok_limit"):
                                self._block_unconfirmed(plan, pb, reason)
                            else:
                                # 일시 실패만 당일 재시도 허용
                                if not pb.get("extra"):
                                    plan["last_buy_date"] = None
                                store.add_event(
                                    plan["id"], "BUY_FAIL",
                                    f"{step_n or '?'}차 매수 실패: {reason}",
                                    save=False,
                                )
                                notes.append(f"{plan.get('name')} 매수 실패: {reason}")
                            changed = True
                        elif age_min > _BUY_PENDING_TIMEOUT_MIN:
                            plan["pending_buy"] = None
                            if pb.get("fok_limit"):
                                self._block_unconfirmed(plan, pb, "확인 매수 체결 조회 시간 초과")
                            store.add_event(plan["id"], "BUY_FAIL", f"{pb.get('step')}차 매수 체결 확인 시간 초과",
                                            save=False)
                            changed = True

                ps = plan.get("pending_sell")
                pos = mine.get(code)
                if ps and ps.get("status") == "SENT":
                    sent = _parse_iso(ps.get("sent_utc")) or _utc_naive()
                    q = db.query(SellOrder).filter(SellOrder.created_at >= sent - timedelta(seconds=10),
                                                   SellOrder.stock_code == code)
                    if pos:
                        q = q.filter(SellOrder.position_id == pos["id"])
                    so = q.order_by(SellOrder.id.desc()).first()
                    if so is None:
                        if (_utc_naive() - sent).total_seconds() / 60.0 > _SELL_SENT_RETRY_MIN:
                            ps["status"] = "QUEUED"
                            changed = True
                    elif so.status == "COMPLETED":
                        self._apply_sell(plan, ps, so)
                        changed = True
                    elif so.status in ("FAILED", "CANCELLED"):
                        for r in ps.get("rules") or []:
                            if r in ("S0", "S1", "S2", "S3") or is_ladder_rule(r) or is_stop_loss_rule(r):
                                plan.setdefault("sell_flags", {}).pop(r, None)
                        plan["pending_sell"] = None
                        store.add_event(plan["id"], "SELL_FAIL", f"매도 실패: {so.sell_reason_detail or so.status}",
                                        save=False)
                        changed = True

                if (plan.get("fills") and not pos and not plan.get("pending_buy")
                        and not (plan.get("pending_sell") or {}).get("status") == "SENT"
                        and plan.get("status") != "DONE"):
                    closed = (
                        db.query(Position)
                        .filter(Position.stock_code == code, Position.strategy_key == STRATEGY_KEY,
                                Position.status != "HOLDING")
                        .order_by(Position.id.desc())
                        .first()
                    )
                    if closed is not None:
                        plan["status"] = "DONE"
                        plan["pending_sell"] = None
                        plan["closed_at"] = now_kst().isoformat(timespec="seconds")
                        store.add_event(plan["id"], "DONE", f"보유 0주 — 사이클 종료 ({closed.status})", save=False)
                        notes.append(f"{plan.get('name')} 사이클 종료")
                        changed = True
            break
        if changed:
            store.save()
            self._snap_cache.clear()
        for n in notes:
            _log(f"매수사다리 {n}")
        return mine

    @staticmethod
    def _block_unconfirmed(plan: dict, pending: dict, reason: str) -> None:
        message = f"확인 매수 결과 점검 필요 · {reason}"
        set_buy_block(plan, kind="check_fill", reason=message, step=pending.get("step"))
        get_ladder_store().add_event(plan["id"], "BUY_BLOCK", message, save=False)
        asyncio.create_task(_send_telegram(
            f"<b>[매수사다리 · 자동매수 차단]</b> {html.escape(plan['code'])} {html.escape(message)}"))

    def _apply_fill(self, plan: Dict[str, Any], pb: Dict[str, Any], fill, notes: List[str]) -> None:
        store = get_ladder_store()
        prof = merge_profile(plan.get("profile"))
        extra = bool(pb.get("extra"))
        step = 0 if extra else len(auto_fills(plan)) + 1
        plan.setdefault("fills", []).append({
            "step": step, "price": int(fill.price), "qty": int(fill.quantity), "fill_id": int(fill.id),
            "order_id": str(fill.order_id or ""), "exec_px": bool(pb.get("fok_limit")),
            "at": now_kst().isoformat(timespec="seconds"), "extra": extra,
        })
        plan.pop("add_watch", None)
        plan["pending_buy"] = None
        clear_buy_block(plan)
        label = "수동 추가" if extra else f"{step}차"
        msg = f"{label} 체결 {int(fill.quantity)}주 @ {_won(fill.price)}"
        if plan.get("status") == "RSI_WAIT":
            plan["status"] = "ACTIVE"
        if not extra and step >= int(prof["max_steps"]) and plan.get("status") == "ACTIVE":
            plan["status"] = "FULL"
            msg += f" — {step}차 완료(FULL), 이후는 수동 판단"
            asyncio.create_task(_send_telegram(
                f"<b>[매수사다리 · {step}차 완료]</b> {html.escape(plan.get('name') or '')} ({plan['code']}) "
                f"사다리 소진 — 추가 매수는 수동으로 판단하세요."
            ))
        store.add_event(plan["id"], "FILL", msg, save=False)
        notes.append(f"{plan.get('name')} {msg}")

    async def _refine_fill_prices(self) -> None:
        """체결 기록가(주문 직전 현재가)를 ka10076 실제 체결가로 보정 — 다음 차수 트리거 기준."""
        todo = [
            (plan, f) for plan in self.my_plans(open_only=True) for f in plan.get("fills") or []
            if f.get("order_id") and not f.get("exec_px") and int(f.get("px_tries") or 0) < _EXEC_PX_MAX_TRIES
        ]
        if not todo or time.time() < self._exec_px_after:
            return
        self._exec_px_after = time.time() + _EXEC_PX_INTERVAL_SEC
        from api.kiwoom_api import kiwoom_api

        store = get_ladder_store()
        rows_by_code: Dict[str, Optional[List[Dict[str, Any]]]] = {}
        for plan, f in todo:
            code = plan["code"]
            if code not in rows_by_code:
                try:
                    res = await kiwoom_api.get_executions(sell_tp="2", stk_cd=code)
                    rows_by_code[code] = res.get("items") or [] if res.get("success") else None
                except Exception as e:
                    logger.debug(f"[LADDER] 체결내역 조회 실패 {code}: {e}")
                    rows_by_code[code] = None
            rows = rows_by_code[code]
            if rows is None:
                continue
            f["px_tries"] = int(f.get("px_tries") or 0) + 1
            px = execution_avg_price(rows, f["order_id"])
            if not px:
                continue
            f["exec_px"] = True
            old = int(f.get("price") or 0)
            if px == old:
                continue
            f["quote_price"] = old
            f["price"] = px
            self._update_fill_row(f.get("fill_id"), px)
            label = "수동 추가" if f.get("extra") else f"{f.get('step')}차"
            store.add_event(plan["id"], "FILL_PX", f"{label} 체결가 보정 {_won(old)} → {_won(px)} (실제 체결가)",
                            save=False)
            _log(f"매수사다리 {plan.get('name')} {label} 체결가 보정 {_won(old)} → {_won(px)}", stock_code=code)
        store.save()
        self._snap_cache.clear()

    @staticmethod
    def _update_fill_row(fill_id: Any, price: int) -> None:
        from core.models import PositionBuyFill, get_db

        if not fill_id:
            return
        try:
            for db in get_db():
                row = db.query(PositionBuyFill).filter(PositionBuyFill.id == int(fill_id)).first()
                if row is not None:
                    row.price = int(price)
                    row.amount = int(price) * int(row.quantity or 0)
                    db.commit()
                break
        except Exception as e:
            logger.debug(f"[LADDER] 체결 이력 가격 갱신 실패 {fill_id}: {e}")

    def _apply_sell(self, plan: Dict[str, Any], ps: Dict[str, Any], so) -> None:
        store = get_ladder_store()
        qty = int(so.sell_quantity or ps.get("sent_qty") or 0)
        plan.setdefault("sells", []).append({
            "rules": ps.get("rules"), "qty": qty, "price": int(so.sell_price or 0),
            "pnl": int(so.profit_loss or 0) if so.profit_loss is not None else None,
            "at": now_kst().isoformat(timespec="seconds"), "sell_order_id": int(so.id),
        })
        plan["pending_sell"] = None
        labels = " + ".join(sell_rule_label(r) for r in ps.get("rules") or [])
        store.add_event(plan["id"], "SELL_FILL", f"매도 체결 {qty}주 @ {_won(so.sell_price)} — {labels}", save=False)

    # ───────────────────────── 수동 조작 (API) ─────────────────────────

    def _get_plan(self, plan_id: str) -> Dict[str, Any]:
        plan = get_ladder_store().get(plan_id)
        if not plan or plan.get("account_mode", _account_mode()) != _account_mode():
            raise LadderError("계획을 찾을 수 없습니다")
        return plan

    @staticmethod
    def _assert_state_consistent() -> None:
        if get_ladder_store().verify_disk_state():
            raise LadderError(
                "매수사다리 상태 파일이 실행 중 변경되어 안전을 위해 주문을 중지했습니다. 감사 로그를 확인하세요."
            )

    async def create_plan(self, *, code: str, name: str, budget: int, profile: Dict[str, Any],
                          memo: str = "", buy_now: bool = False) -> Dict[str, Any]:
        from utils.rwm_bowl import normalize_code

        self._assert_state_consistent()
        store = get_ladder_store()
        code = normalize_code(code)
        if not code:
            raise LadderError("종목코드가 올바르지 않습니다")
        if any(p["code"] == code for p in self.my_plans(open_only=True)):
            raise LadderError("이미 진행 중인 사다리가 있습니다")
        if int(budget) <= 0:
            raise LadderError("예산을 입력하세요")
        _require_entry_price(profile)
        _, others = self._holdings()
        if code in others:
            raise LadderError(f"다른 전략({others[code]})이 보유 중인 종목입니다")
        if not name:
            name = await self.resolve_name(code) or code
        plan = store.create_plan(code=code, name=name, budget=int(budget), profile=profile, memo=memo)
        plan["account_mode"] = _account_mode()
        store.save()
        result: Dict[str, Any] = {"plan": plan}
        if buy_now:
            try:
                result["buy"] = await self.manual_buy(plan["id"])
            except LadderError as e:
                result["buy_error"] = str(e)
        return result

    def update_plan(self, plan_id: str, *, budget: Optional[int] = None, memo: Optional[str] = None,
                    profile: Optional[Dict[str, Any]] = None, name: Optional[str] = None) -> Dict[str, Any]:
        store = get_ladder_store()
        plan = self._get_plan(plan_id)
        if plan.get("fills") or plan.get("pending_buy"):
            raise LadderError("매수가 시작되어 수정할 수 없습니다")
        if plan.get("status") != "RSI_WAIT":
            raise LadderError("진입 대기일 때만 수정할 수 있습니다")
        if profile:
            merged = {**(plan.get("profile") or {}), **profile}
            _require_entry_price(merged)
            plan["profile"] = merge_profile(merged)
        if name is not None and str(name).strip():
            plan["name"] = str(name).strip()
        if budget is not None and int(budget) > 0:
            plan["budget"] = int(budget)
        if memo is not None:
            plan["memo"] = memo
        store.add_event(plan_id, "UPDATE", "설정 변경")
        self._snap_cache.pop(plan_id, None)
        return plan

    def set_sell_ladder(self, plan_id: str, sell_ladder: Dict[str, Any]) -> Dict[str, Any]:
        """매도사다리 등록·변경·해제. 켜져 있으면 S1~S3 익절 대신 이 차수들로 매도한다.
        이미 매도된 차수(같은 규칙)는 sell_flags 로 다시 매도하지 않는다."""
        store = get_ladder_store()
        plan = self._get_plan(plan_id)
        if plan.get("status") == "DONE":
            raise LadderError("종료된 계획입니다")
        if (plan.get("pending_sell") or {}).get("status") in ("HOLD", "QUEUED", "SENT"):
            raise LadderError("매도 대기 중에는 매도사다리를 바꿀 수 없습니다")
        sl = normalize_sell_ladder(sell_ladder)
        if sell_ladder.get("enabled") and not sl["enabled"]:
            raise LadderError("유효한 매도 차수가 없습니다 (가격 또는 이평선 + 비중% 필요)")
        if sl["enabled"] and sum(lv["pct"] for lv in sl["levels"]) < 99.5:
            raise LadderError("매도 비중 합계가 100%가 되어야 합니다")
        plan["sell_ladder"] = sl
        if sl["enabled"]:
            keep = {sell_ladder_rule(i, lv) for i, lv in enumerate(sl["levels"])}
            arm = plan.get("sell_arm_flags") or {}
            plan["sell_arm_flags"] = {k: v for k, v in arm.items() if k in keep}
            bits = [f"{len(sl['levels'])}개 차수"]
            if sl.get("stop_loss_price"):
                bits.append(f"손절가 {_won(sl['stop_loss_price'])}")
            if sl.get("arm_pct"):
                bits.append(f"익절무장 +{sl['arm_pct']:g}%")
            cross_n = sum(1 for lv in sl["levels"] if lv.get("arm") == "cross")
            if cross_n:
                bits.append(f"상회·하회확인 {cross_n}")
            msg = "매도사다리 등록 — " + " · ".join(bits)
        else:
            plan["sell_arm_flags"] = {}
            msg = "매도사다리 해제 — 기본 익절(S1~S3) 사용"
        store.add_event(plan_id, "SELL_LADDER", msg)
        self._snap_cache.pop(plan_id, None)
        return plan

    async def replan(self, plan_id: str, *, remaining_budget: int, gaps: List[float],
                     expected_revision: str, rules: Optional[List[dict]] = None, apply: bool = False) -> dict:
        """확인한 보유·체결 기준이 그대로일 때에만 장중 감시와 직렬화해 적용한다."""
        async with self._lock:
            self._assert_state_consistent()
            plan = self._get_plan(plan_id)
            if plan.get("pending_buy") or plan.get("pending_sell"):
                raise LadderError("매수·매도 대기 중에는 변경할 수 없습니다.")
            if plan["status"] != "ACTIVE" or len(auto_fills(plan)) >= merge_profile(plan.get("profile"))["max_steps"]:
                raise LadderError("남은 차수가 있는 감시 중인 계획만 변경할 수 있습니다.")
            mine, others = self._holdings()
            pos = mine.get(plan["code"]) or {}
            if plan["code"] in others or not pos.get("qty") or not pos.get("avg"):
                raise LadderError("사다리 보유 수량과 평단을 확인할 수 없습니다.")
            if revision(plan, pos) != expected_revision:
                raise LadderError("체결·보유 또는 계획이 변경되었습니다. 창을 닫고 새로고침하세요.")
            try:
                changes = propose(plan, remaining_budget, gaps, rules)
            except ValueError as exc:
                raise LadderError(str(exc)) from exc
            before = projection(plan, pos)
            after = projection({**plan, **changes}, pos)
            zero = next((r for r in after["rows"] if not r["qty"]), None)
            error = ""
            if zero:
                error = f"{zero['step']}차 예상 수량이 0주입니다. 예산이나 간격을 조정하세요."
            elif before["rows"] == after["rows"]:
                error = "변경된 차수 설정이 없습니다."
            if not apply:
                return {"before": before, "after": after, "error": error}
            if error:
                raise LadderError(error)

            store = get_ladder_store()
            original = dict(plan)
            events = list(store.data.get("events", []))
            plan.update(changes)
            plan.pop("add_watch", None)
            def summary(result):
                return f"{len(result['rows'])}회 {_won(result['remaining_budget'])}원 · 다음 {_won(result['rows'][0]['price'])}원"

            try:
                store.add_event(plan_id, "REPLAN", f"남은 차수 변경: {summary(before)} → {summary(after)}")
            except (OSError, LadderStateConflictError) as exc:
                plan.clear()
                plan.update(original)
                if store.get(plan_id) is plan:
                    store.data["events"] = events
                raise LadderError("계획을 저장하지 못했습니다. 상태를 다시 확인하세요.") from exc
            self._snap_cache.pop(plan_id, None)
            return {"plan_id": plan_id, "after": after}

    async def set_add_buy_paused(self, plan_id: str, paused: bool) -> dict:
        # 이미 진행 중인 감시/신호 생성이 끝난 뒤 적용. 주문 취소나 기존 차단 해제는 하지 않는다.
        async with self._lock:
            self._assert_state_consistent()
            plan = self._get_plan(plan_id)
            if plan["status"] != "ACTIVE":
                raise LadderError("감시 중인 보유 계획에서만 추가매수 보류를 변경할 수 있습니다.")
            if bool(plan.get("add_buy_paused")) != paused:
                plan["add_buy_paused"] = paused
                plan.pop("add_watch", None)
                get_ladder_store().add_event(plan_id, "ADD_BUY_PAUSE" if paused else "ADD_BUY_RESUME",
                                             "자동 추가매수 보류 · 매도 판정 유지" if paused else "자동 추가매수 보류 해제")
            return {"paused": paused, "pending_buy": bool(plan.get("pending_buy"))}

    def pause(self, plan_id: str) -> Dict[str, Any]:
        plan = self._get_plan(plan_id)
        if plan["status"] in ("PAUSED", "DONE"):
            return plan
        plan["paused_from"] = plan["status"]
        plan.pop("add_watch", None)
        plan["status"] = "PAUSED"
        get_ladder_store().add_event(plan_id, "PAUSE", "일시정지")
        return plan

    def resume(self, plan_id: str) -> Dict[str, Any]:
        plan = self._get_plan(plan_id)
        if plan["status"] != "PAUSED":
            return plan
        prev = plan.get("paused_from") or ("ACTIVE" if plan.get("fills") else "RSI_WAIT")
        plan["status"] = prev
        plan["paused_from"] = None
        if (buy_block_of(plan) or {}).get("kind") != "check_fill" and clear_buy_block(plan):
            get_ladder_store().add_event(plan_id, "BUY_UNBLOCK", "재개 시 매수 차단 해제", save=False)
        get_ladder_store().add_event(plan_id, "RESUME", f"재개 → {prev}")
        return plan

    def clear_buy_block(self, plan_id: str) -> Dict[str, Any]:
        """예수금 부족 등으로 걸린 자동 매수 차단을 수동 해제."""
        plan = self._get_plan(plan_id)
        if not clear_buy_block(plan):
            return plan
        # 같은 날 즉시 재시도 가능하도록 하루 1차수 잠금도 풂
        plan["last_buy_date"] = None
        get_ladder_store().add_event(plan_id, "BUY_UNBLOCK", "매수 차단 수동 해제")
        self._snap_cache.pop(plan_id, None)
        return plan

    def delete(self, plan_id: str) -> None:
        plan = self._get_plan(plan_id)
        mine, _ = self._holdings()
        if plan.get("status") != "DONE" and plan["code"] in mine:
            raise LadderError("보유 중인 계획은 삭제할 수 없습니다 (전량 매도 후 삭제)")
        get_ladder_store().delete_plan(plan_id)

    def finish(self, plan_id: str) -> Dict[str, Any]:
        """보유 없는 계획을 종료 처리 (기록 유지)."""
        plan = self._get_plan(plan_id)
        mine, _ = self._holdings()
        if plan["code"] in mine:
            raise LadderError("보유 중 — 먼저 전량 매도하세요")
        plan["status"] = "DONE"
        plan["closed_at"] = now_kst().isoformat(timespec="seconds")
        get_ladder_store().add_event(plan_id, "DONE", "수동 종료")
        return plan

    async def manual_buy(self, plan_id: str) -> Dict[str, Any]:
        from utils.market_hours import is_krx_session

        self._assert_state_consistent()
        plan = self._get_plan(plan_id)
        if plan["status"] in ("DONE", "PAUSED", "EXITING"):
            raise LadderError(f"{plan['status']} 상태에서는 매수할 수 없습니다")
        if (buy_block_of(plan) or {}).get("kind") == "check_fill":
            raise LadderError("증권사 체결 내역과 보유 수량을 대조한 후 매수차단을 해제하세요.")
        if not is_krx_session():
            raise LadderError("정규장(09:00~15:20)에만 수동 매수할 수 있습니다")
        # 수동 매수는 차단을 풀고 한 번 시도 (실패 시 reconcile이 다시 막음)
        if clear_buy_block(plan):
            plan["last_buy_date"] = None
            get_ladder_store().add_event(plan_id, "BUY_UNBLOCK", "수동 매수 전 매수 차단 해제", save=False)
            get_ladder_store().save()
        schedule = plan.get("step_budgets")
        price = await self._price(plan["code"])
        if not price:
            raise LadderError("현재가 조회 실패")
        async with self._lock:
            if self._get_plan(plan_id) is not plan or schedule != plan.get("step_budgets"):
                raise LadderError("매수 계획이 변경되었습니다. 다시 확인하세요.")
            n_auto = len(auto_fills(plan))
            max_steps = int(merge_profile(plan.get("profile"))["max_steps"])
            extra = n_auto >= max_steps
            step = 0 if extra else n_auto + 1
            qty = step_qty(plan, price, step=step)
            reason = "수동 추가 매수 (사다리 소진 후)" if extra else f"{step}차 수동 매수"
            ok, msg = await self._submit_buy(plan, step=step, qty=qty, price=price, reason=reason, extra=extra)
        if not ok:
            raise LadderError(msg)
        return {"step": step, "qty": qty, "price": price, "message": msg}

    async def manual_sell(self, plan_id: str, mode: str) -> Dict[str, Any]:
        self._assert_state_consistent()
        from utils.market_hours import is_krx_session

        plan = self._get_plan(plan_id)
        if not is_krx_session():
            raise LadderError("정규장에만 수동 매도할 수 있습니다")
        if (plan.get("pending_sell") or {}).get("status") in ("HOLD", "QUEUED", "SENT"):
            raise LadderError("이미 매도 대기 중입니다")
        mine, _ = self._holdings()
        pos = mine.get(plan["code"])
        if not pos or pos["qty"] <= 0:
            raise LadderError("보유 수량이 없습니다")
        hold = int(pos["qty"])
        if mode == "all":
            rule, qty = "MANUAL_ALL", hold
        else:
            rule, qty = "MANUAL_HALF", max(1, hold // 2)
        price = await self._price(plan["code"]) or pos.get("current_price") or 0
        self._queue_sell(plan, [rule], qty, int(price), hold)
        if mode == "all" and plan["status"] in ("ACTIVE", "FULL", "RSI_WAIT"):
            plan["status"] = "EXITING"
        get_ladder_store().save()
        return {"rule": rule, "qty": qty, "hold": hold}

    def set_enabled(self, on: bool) -> bool:
        get_ladder_store().set_enabled(on)
        return get_ladder_store().enabled

    # ───────────────────────── UI 스냅샷 ─────────────────────────

    async def plan_view(self, plan: Dict[str, Any], mine: Dict[str, Dict[str, Any]], *,
                        force: bool = False, allow_fetch: bool = True) -> Dict[str, Any]:
        from utils.market_hours import is_krx_session

        pid = plan["id"]
        cached = self._snap_cache.get(pid)
        if cached and not force and time.time() - cached[0] < _SNAPSHOT_TTL:
            market = cached[1]
        else:
            market = await self._market_view(plan, allow_fetch=allow_fetch)
            if not market.get("pending"):
                self._snap_cache[pid] = (time.time(), market)
        pos = mine.get(plan["code"]) or {}
        hold, avg = int(pos.get("qty") or 0), int(pos.get("avg") or 0)
        held_px = int(pos.get("current_price") or 0)
        if market.get("price_live"):
            price = int(market.get("price") or 0) or held_px
        elif held_px and is_krx_session():
            price = held_px
        else:
            price = int(market.get("price") or 0) or held_px
        trig = plan_trigger(plan)
        next_rule = step_rule(plan, len(auto_fills(plan)) + 1)
        editable = (plan.get("status") == "ACTIVE" and trig and hold > 0 and avg > 0
                    and not plan.get("pending_buy") and not plan.get("pending_sell"))
        exit_preview = None
        if hold > 0 and avg > 0 and price and market.get("ma"):
            ex = evaluate_exit(plan, price=float(price), avg=float(avg), hold=hold, ma=market["ma"])
            exit_preview = {"sells": ex["sells"], "armed": ex["armed"], "peak_pct": round(ex["peak_pct"], 2)}
        invested = sum(int(f["price"]) * int(f["qty"]) for f in plan.get("fills") or [])
        return {
            **plan,
            "hold": hold,
            "avg": avg,
            "price": price,
            "pnl_pct": round((price / avg - 1) * 100, 2) if avg and price else None,
            "eval_amount": hold * int(price or 0),
            "invested": invested,
            "auto_steps": len(auto_fills(plan)),
            "replan_revision": revision(plan, pos) if editable else None,
            "next_trigger": trig if plan.get("status") == "ACTIVE" else None,
            "next_rule": next_rule,
            "next_cap": confirmation_cap(trig, next_rule) if trig and "cap_pct" in next_rule else None,
            "next_qty": step_qty(plan, trig, step=len(auto_fills(plan)) + 1) if trig else None,
            "market": market,
            "exit_preview": exit_preview,
        }

    async def _market_view(self, plan: Dict[str, Any], *, allow_fetch: bool = True) -> Dict[str, Any]:
        if plan.get("status") == "DONE":
            return {}
        now = now_kst()
        try:
            price, bars, weekly, price_live = await self._market_inputs(
                plan["code"], now, allow_fetch=allow_fetch,
            )
        except Exception as e:
            return {"error": f"시세 조회 실패: {e}"}
        if not bars:
            if allow_fetch:
                return {"error": "일봉 없음", "price": price}
            return {"error": "일봉 불러오는 중", "price": price, "pending": True, "price_live": False}
        from utils.rwm_bowl import sma_series

        closes = [float(b["close"]) for b in bars]
        entry = evaluate_entry(bars, plan.get("profile") or {}, weekly_bars=weekly) if len(bars) >= 61 else None
        tail = 150
        series = {f"ma{n}": [round(v, 1) if v is not None else None for v in sma_series(closes, n)[-tail:]]
                  for n in (5, 10, 20, 60)}
        return {
            "price": price,
            "price_live": price_live,
            "ma": moving_averages(closes),
            "entry": entry,
            "chart": {
                "dates": [b["date"].isoformat() for b in bars[-tail:]],
                "close": [round(c, 1) for c in closes[-tail:]],
                **series,
            },
        }

    async def state(self, *, force: bool = False, plan_id: Optional[str] = None,
                    holdings: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
        """화면용 상태. 키움 호출은 하지 않고, 없는 일봉·장중 현재가는 뒤에서 채운다."""
        store = get_ladder_store()
        mine = holdings if holdings is not None else self._holdings()[0]
        plans = self.my_plans()
        now = now_kst()
        if force:
            self._snap_cache.clear()
            self._quote_after = 0.0
        open_plans = [p for p in plans if not plan_id or p["id"] == plan_id]
        missing: List[str] = []
        stale: List[str] = []
        quote_codes: List[str] = []
        for p in open_plans:
            if p.get("status") == "DONE":
                continue
            bars, fresh = self._bar_entry(p["code"], now)
            quote_codes.append(p["code"])
            if not bars:
                missing.append(p["code"])
            elif not fresh:
                stale.append(p["code"])
        if missing or stale:
            self._schedule_warm(missing + stale)
        elif quote_codes:
            self._schedule_quotes(quote_codes, now)
        views = []
        for p in open_plans:
            views.append(await self.plan_view(p, mine, force=force, allow_fetch=False))
        settings = _load_settings()
        warming = bool(missing or stale or self._warm_inflight)
        from utils.market_hours import is_krx_trading_day, trading_day_block_reason

        return {
            "enabled": store.enabled,
            "cash_alert_enabled": bool(store.data.get("cash_alerts", {}).get(_account_mode(), {}).get("enabled")),
            "auto_trade_on": bool(getattr(settings, "is_enabled", False)) if settings else False,
            "account_mode": _account_mode(),
            "now": now.isoformat(timespec="seconds"),
            "judge_time": f"{JUDGE_HM[0]:02d}:{JUDGE_HM[1]:02d}",
            "is_trading_day": is_krx_trading_day(now),
            "trading_day_block_reason": trading_day_block_reason(now),
            "last_judge": store.data.get("last_judge") or {},
            "plans": views,
            "events": list(reversed((store.data.get("events") or [])[-100:])),
            "warming": warming,
        }

    # ───────────────────────── 장후 요약 ─────────────────────────

    async def _send_summary(self) -> None:
        mine, _ = self._holdings()
        plans = self.my_plans(open_only=True)
        if not plans:
            return
        lines = ["<b>[매수사다리 · 장후 요약]</b>"]
        for p in plans:
            pos = mine.get(p["code"]) or {}
            hold, avg = pos.get("qty") or 0, pos.get("avg") or 0
            cur = pos.get("current_price") or 0
            pnl = f"{(cur / avg - 1) * 100:+.1f}%" if avg and cur else "-"
            extra = " · 추세 붕괴 보류" if collapse_active(p) else ""
            lines.append(
                f"• {html.escape(p.get('name') or p['code'])} {p['status']} "
                f"{len(auto_fills(p))}/{merge_profile(p.get('profile'))['max_steps']}차 · "
                f"{hold}주 · 평단 {_won(avg)} · {pnl}{extra}"
            )
        await _send_telegram("\n".join(lines))


rsi_ladder_scheduler = RsiLadderScheduler()
