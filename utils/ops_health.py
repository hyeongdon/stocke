"""운영(Ops) 헬스 집계 — `/ops/health`와 워치독이 공유.

수집(`collect_ops_health`)은 메모리 하트비트·DB만 읽고 키움 API를 호출하지 않는다.
판정(`evaluate_issues`)은 스냅샷 dict만 받는 순수 함수라 단위 테스트가 쉽다.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from core.config import Config
from utils import engine_heartbeat as hb
from utils.datetime_kst import kst_now_iso, kst_today, now_kst, utc_now_naive

logger = logging.getLogger(__name__)

LEVEL_ORDER = {"ok": 0, "info": 1, "warn": 2, "critical": 3}

ENGINE_LABELS = {
    hb.SCANNER: "스캐너",
    hb.BUY_EXECUTOR: "매수 실행기",
    hb.STOP_LOSS: "손절/동기화",
}

# 잔고 스냅샷이 이보다 오래되면 정합 판정을 하지 않는다
_ACCOUNT_SNAPSHOT_MAX_AGE_SEC = 600
# 손절 세션 중 잔고 조회 성공이 이보다 오래 없으면 경고
_BALANCE_FAIL_WARN_SEC = 600


def _issue(
    key: str,
    level: str,
    message: str,
    *,
    grace_sec: int,
    cooldown_sec: int,
    notify: bool = True,
) -> Dict[str, Any]:
    return {
        "key": key,
        "level": level,
        "message": message,
        "grace_sec": int(grace_sec),
        "cooldown_sec": int(cooldown_sec),
        "notify": notify,
    }


def evaluate_issues(snapshot: Dict[str, Any]) -> List[Dict[str, Any]]:
    """스냅샷 → 이상 징후 목록.

    grace_sec: 조건이 연속으로 이 시간 이상 유지돼야 알림(일시적 전이 무시).
    cooldown_sec: 같은 key 재알림 최소 간격.
    """
    issues: List[Dict[str, Any]] = []

    for component, eng in (snapshot.get("engine") or {}).items():
        label = ENGINE_LABELS.get(component, component)
        if eng.get("dead"):
            issues.append(_issue(
                f"engine.dead.{component}",
                "critical",
                f"{label} 루프 중지됨 — 세션 중인데 태스크가 살아 있지 않음",
                grace_sec=150,
                cooldown_sec=5 * 60,
            ))
        elif eng.get("stale"):
            age = eng.get("age_sec")
            age_txt = f"{int(age // 60)}분 {int(age % 60)}초" if age is not None else "기록 없음"
            issues.append(_issue(
                f"engine.stale.{component}",
                "critical",
                f"{label} 사이클 지연 — 마지막 {age_txt} 전 (임계 {int(eng.get('stale_threshold_sec') or 0)}초)",
                grace_sec=60,
                cooldown_sec=10 * 60,
            ))

    auth = snapshot.get("auth") or {}
    if auth.get("in_session") and not auth.get("token_valid"):
        issues.append(_issue(
            "auth.token",
            "critical",
            "키움 토큰 무효 — 갱신/재인증 실패 가능 (주문·조회 실패 위험)",
            grace_sec=300,
            cooldown_sec=15 * 60,
        ))

    rl = snapshot.get("api_rate_limit") or {}
    if str(rl.get("status") or "").lower() == "limited":
        issues.append(_issue(
            "api.rate_limited",
            "warn",
            f"키움 API 호출 제한(LIMITED) 지속 — {rl.get('seconds_until_available') or 0:.0f}초 후 해제 예정",
            grace_sec=10 * 60,
            cooldown_sec=20 * 60,
        ))

    pos = snapshot.get("positions") or {}
    missing = pos.get("missing_in_account") or []
    if missing:
        names = ", ".join(m.get("name") or m.get("code") for m in missing[:5])
        more = f" 외 {len(missing) - 5}종" if len(missing) > 5 else ""
        issues.append(_issue(
            "position.drift",
            "warn",
            f"잔고 불일치 — DB 보유인데 계좌에 없음: {names}{more}",
            grace_sec=15 * 60,
            cooldown_sec=30 * 60,
        ))
    if pos.get("balance_stale"):
        age = pos.get("balance_age_sec")
        age_txt = f"{int(age // 60)}분" if age is not None else "오늘 기록 없음"
        issues.append(_issue(
            "position.balance_fail",
            "warn",
            f"계좌 잔고 조회 실패 지속 — 마지막 성공 {age_txt} 전",
            grace_sec=120,
            cooldown_sec=30 * 60,
        ))

    sig = snapshot.get("signals") or {}
    backlog = int(sig.get("pending_old_count") or 0)
    if sig.get("in_session") and backlog >= int(sig.get("backlog_threshold") or 1):
        oldest = sig.get("pending_oldest_sec")
        oldest_txt = f"{int(oldest // 60)}분" if oldest else "-"
        issues.append(_issue(
            "signal.pending_backlog",
            "warn",
            f"PENDING 매수 신호 적체 {backlog}건 (가장 오래된 {oldest_txt})",
            grace_sec=120,
            cooldown_sec=30 * 60,
        ))

    halt = snapshot.get("daily_halt_reason")
    if halt:
        issues.append(_issue(
            f"ops.daily_halt.{kst_today().isoformat()}",
            "info",
            f"일일 한도로 신규 매수 중단 — {halt}",
            grace_sec=0,
            cooldown_sec=24 * 3600,
        ))

    return issues


def summarize(issues: List[Dict[str, Any]]) -> Dict[str, Any]:
    level = "ok"
    for it in issues:
        if LEVEL_ORDER.get(it["level"], 0) > LEVEL_ORDER[level]:
            level = it["level"]
    critical = [i for i in issues if i["level"] == "critical"]
    warn = [i for i in issues if i["level"] == "warn"]
    if not issues:
        summary = "정상"
    else:
        head = (critical or warn or issues)[0]["message"]
        extra = len(issues) - 1
        summary = head + (f" 외 {extra}건" if extra > 0 else "")
    return {"ok": not critical, "level": level, "summary": summary}


def _engine_states(settings, now: datetime) -> Dict[str, Dict[str, Any]]:
    from managers.auto_trade_scanner import auto_trade_scanner
    from managers.buy_order_executor import buy_order_executor
    from managers.stop_loss_manager import stop_loss_manager
    from utils.auto_trade_engine import auto_trade_engines_allowed

    factor = float(Config.OPS_STALE_FACTOR or 2.0)
    grace = float(Config.OPS_STALE_GRACE_SEC or 60)
    enabled = bool(settings and settings.is_enabled)
    allowed, _ = auto_trade_engines_allowed()
    buy_session = enabled and allowed

    scan_task = getattr(auto_trade_scanner, "_task", None)
    scanner_alive = bool(
        auto_trade_scanner.is_running and scan_task is not None and not scan_task.done()
    )
    scan_interval = auto_trade_scanner._effective_scan_interval(settings)
    scan_dur = float(getattr(auto_trade_scanner, "_last_scan_duration_sec", None) or 0)

    out = {
        hb.SCANNER: hb.classify_engine(
            session_active=buy_session,
            loop_alive=scanner_alive,
            last_cycle_at=hb.last_beat_at(hb.SCANNER),
            expected_interval_sec=scan_interval + scan_dur,
            stale_factor=factor,
            grace_sec=grace,
            now=now,
        ),
        hb.BUY_EXECUTOR: hb.classify_engine(
            session_active=buy_session,
            loop_alive=bool(buy_order_executor.is_running),
            last_cycle_at=hb.last_beat_at(hb.BUY_EXECUTOR),
            expected_interval_sec=buy_order_executor._poll_interval(settings),
            stale_factor=factor,
            grace_sec=grace,
            now=now,
        ),
        hb.STOP_LOSS: hb.classify_engine(
            session_active=stop_loss_manager.is_monitoring_active(),
            loop_alive=stop_loss_manager.monitoring_task_running(),
            last_cycle_at=hb.last_beat_at(hb.STOP_LOSS),
            expected_interval_sec=max(60, int(stop_loss_manager.monitoring_interval or 30)),
            stale_factor=factor,
            grace_sec=grace,
            now=now,
        ),
    }
    for component, row in out.items():
        row["last_mode"] = hb.last_mode(component)
    return out


def _positions_snapshot(now: datetime, stop_session: bool) -> Dict[str, Any]:
    from api.kiwoom_api import KiwoomAPI
    from core.config import get_account_mode
    from core.models import Position, get_db
    from managers.stop_loss_helpers import _within_buy_settle_grace
    from managers.stop_loss_manager import stop_loss_manager

    snap = stop_loss_manager.account_sync_snapshot()
    ok_at: Optional[datetime] = snap.get("last_balance_ok_at")
    balance_age = (now - ok_at).total_seconds() if ok_at else None
    mode = get_account_mode()

    rows = []
    for db in get_db():
        rows = [
            p for p in db.query(Position).filter(Position.status == "HOLDING").all()
            if getattr(p, "account_mode", None) in (None, mode)
        ]
        break

    db_by_code = {}
    for p in rows:
        code = KiwoomAPI.normalize_stock_code(p.stock_code)
        if code:
            db_by_code.setdefault(code, p)

    missing_in_account: List[Dict[str, Any]] = []
    missing_in_db: List[str] = []
    fresh = balance_age is not None and balance_age <= _ACCOUNT_SNAPSHOT_MAX_AGE_SEC
    if fresh:
        acct = snap.get("account_codes") or set()
        for code, p in db_by_code.items():
            if code in acct or _within_buy_settle_grace(p):
                continue
            missing_in_account.append({"code": code, "name": p.stock_name})
        missing_in_db = sorted(c for c in acct if c not in db_by_code)

    loop_alive = stop_loss_manager.monitoring_task_running()
    balance_stale = bool(
        stop_session
        and loop_alive
        and (balance_age is None or balance_age > _BALANCE_FAIL_WARN_SEC)
    )
    return {
        "holding_count": len(rows),
        "account_snapshot_at": ok_at.isoformat(timespec="seconds") if ok_at else None,
        "balance_age_sec": round(balance_age, 1) if balance_age is not None else None,
        "balance_stale": balance_stale,
        "missing_in_account": missing_in_account,
        # 수동 보유 종목은 DB에 없을 수 있어 표시만 하고 알림 대상은 아님
        "missing_in_db": missing_in_db,
        "missing_strikes": len(snap.get("missing_strikes") or {}),
    }


def _signals_snapshot(buy_session: bool) -> Dict[str, Any]:
    from core.config import get_account_mode
    from core.models import PendingBuySignal, get_db

    stale_min = max(1, int(Config.OPS_PENDING_STALE_MIN or 15))
    cutoff = utc_now_naive() - timedelta(minutes=stale_min)
    mode = get_account_mode()
    old: List[PendingBuySignal] = []
    for db in get_db():
        old = [
            s for s in db.query(PendingBuySignal).filter(
                PendingBuySignal.status == "PENDING",
                PendingBuySignal.detected_at < cutoff,
            ).all()
            if getattr(s, "account_mode", None) in (None, mode)
        ]
        break
    oldest_sec = None
    if old:
        oldest = min(s.detected_at for s in old)
        oldest_sec = round((utc_now_naive() - oldest).total_seconds(), 0)
    return {
        "in_session": buy_session,
        "pending_old_count": len(old),
        "pending_oldest_sec": oldest_sec,
        "stale_after_min": stale_min,
        "backlog_threshold": max(1, int(Config.OPS_PENDING_BACKLOG_COUNT or 3)),
    }


def collect_snapshot() -> Dict[str, Any]:
    from api.api_rate_limiter import api_rate_limiter
    from api.token_manager import get_token_manager
    from managers.stop_loss_manager import stop_loss_manager
    from utils.auto_trade_engine import check_daily_limits, get_auto_trade_settings_sync

    now = now_kst()
    settings = get_auto_trade_settings_sync()
    engine = _engine_states(settings, now)
    stop_session = engine[hb.STOP_LOSS]["session_active"]
    buy_session = engine[hb.SCANNER]["session_active"]

    snapshot: Dict[str, Any] = {"engine": engine}

    try:
        snapshot["auth"] = {
            "in_session": stop_session,
            "token_valid": get_token_manager().is_token_valid(),
        }
    except Exception as e:
        logger.debug("ops health auth 생략: %s", e)
        snapshot["auth"] = {"in_session": stop_session, "token_valid": None}

    try:
        rl = api_rate_limiter.get_status_info()
        snapshot["api_rate_limit"] = {
            "status": rl.get("status"),
            "usage_percent": round(float(rl.get("usage_percent") or 0), 1),
            "seconds_until_available": float(rl.get("seconds_until_available") or 0),
        }
    except Exception as e:
        logger.debug("ops health rate limit 생략: %s", e)
        snapshot["api_rate_limit"] = {}

    try:
        snapshot["positions"] = _positions_snapshot(now, stop_session)
    except Exception as e:
        logger.warning("ops health 포지션 집계 실패: %s", e)
        snapshot["positions"] = {"error": str(e)}

    try:
        snapshot["signals"] = _signals_snapshot(buy_session)
    except Exception as e:
        logger.warning("ops health 신호 집계 실패: %s", e)
        snapshot["signals"] = {"error": str(e)}

    try:
        snapshot["daily_halt_reason"] = check_daily_limits(settings) if settings else None
    except Exception as e:
        logger.debug("ops health 일일한도 생략: %s", e)
        snapshot["daily_halt_reason"] = None

    snapshot["auto_trade_enabled"] = bool(settings and settings.is_enabled)
    snapshot["mock_mode"] = bool(Config.KIWOOM_USE_MOCK_ACCOUNT)
    snapshot["stop_loss_session"] = stop_session
    snapshot["monitor_interval_sec"] = stop_loss_manager.monitoring_interval
    return snapshot


def collect_ops_health() -> Dict[str, Any]:
    snapshot = collect_snapshot()
    issues = evaluate_issues(snapshot)
    head = summarize(issues)
    return {
        **head,
        **snapshot,
        "issues": [
            {"key": i["key"], "level": i["level"], "message": i["message"]}
            for i in issues
        ],
        "timestamp": kst_now_iso(),
    }
