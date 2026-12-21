from datetime import timedelta

from utils import engine_heartbeat as hb
from utils.datetime_kst import now_kst
from utils.ops_health import evaluate_issues, summarize


def _classify(**overrides):
    now = now_kst()
    kwargs = dict(
        session_active=True,
        loop_alive=True,
        last_cycle_at=now - timedelta(seconds=10),
        expected_interval_sec=60,
        stale_factor=2.0,
        grace_sec=60,
        now=now,
    )
    kwargs.update(overrides)
    return hb.classify_engine(**kwargs)


def test_engine_ok_when_recent_cycle():
    row = _classify()
    assert row["state"] == "ok"
    assert row["stale"] is False and row["dead"] is False
    assert row["stale_threshold_sec"] == 180


def test_engine_stopped_outside_session_even_if_old():
    row = _classify(session_active=False, loop_alive=False, last_cycle_at=None)
    assert row["state"] == "stopped"
    assert not row["stale"] and not row["dead"]


def test_engine_dead_when_loop_not_alive_in_session():
    row = _classify(loop_alive=False)
    assert row["state"] == "failed"
    assert row["dead"] is True


def test_engine_stale_beyond_threshold():
    now = now_kst()
    row = _classify(now=now, last_cycle_at=now - timedelta(seconds=181))
    assert row["state"] == "failed"
    assert row["stale"] is True


def test_engine_lagging_before_stale():
    now = now_kst()
    row = _classify(now=now, last_cycle_at=now - timedelta(seconds=150))
    assert row["state"] == "lagging"


def test_engine_never_beat_in_session_is_stale():
    row = _classify(last_cycle_at=None)
    assert row["stale"] is True


def test_beat_records_mode_and_keeps_previous_mode():
    hb.reset()
    hb.beat(hb.STOP_LOSS, "손절점검")
    hb.beat(hb.STOP_LOSS)
    assert hb.last_mode(hb.STOP_LOSS) == "손절점검"
    assert hb.last_beat_at(hb.STOP_LOSS) is not None
    hb.reset()


def _healthy_snapshot():
    return {
        "engine": {
            "scanner": {"stale": False, "dead": False},
            "buy_executor": {"stale": False, "dead": False},
            "stop_loss": {"stale": False, "dead": False},
        },
        "auth": {"in_session": True, "token_valid": True},
        "api_rate_limit": {"status": "normal"},
        "positions": {"missing_in_account": [], "balance_stale": False, "missing_in_db": ["000660"]},
        "signals": {"in_session": True, "pending_old_count": 0, "backlog_threshold": 3},
        "daily_halt_reason": None,
    }


def test_healthy_snapshot_has_no_issues():
    issues = evaluate_issues(_healthy_snapshot())
    assert issues == []
    head = summarize(issues)
    assert head == {"ok": True, "level": "ok", "summary": "정상"}


def test_manual_holdings_not_in_db_do_not_alert():
    snap = _healthy_snapshot()
    snap["positions"]["missing_in_db"] = ["005930", "035720"]
    assert evaluate_issues(snap) == []


def test_stale_and_dead_engines_are_critical():
    snap = _healthy_snapshot()
    snap["engine"]["stop_loss"] = {"stale": True, "dead": False, "age_sec": 300, "stale_threshold_sec": 180}
    snap["engine"]["scanner"] = {"stale": False, "dead": True}
    issues = evaluate_issues(snap)
    keys = {i["key"]: i for i in issues}
    assert keys["engine.stale.stop_loss"]["level"] == "critical"
    assert keys["engine.dead.scanner"]["level"] == "critical"
    head = summarize(issues)
    assert head["ok"] is False and head["level"] == "critical"


def test_token_invalid_only_alerts_in_session():
    snap = _healthy_snapshot()
    snap["auth"] = {"in_session": False, "token_valid": False}
    assert evaluate_issues(snap) == []
    snap["auth"] = {"in_session": True, "token_valid": False}
    assert [i["key"] for i in evaluate_issues(snap)] == ["auth.token"]


def test_drift_backlog_and_rate_limit_are_warnings():
    snap = _healthy_snapshot()
    snap["positions"]["missing_in_account"] = [{"code": "005930", "name": "삼성전자"}]
    snap["signals"]["pending_old_count"] = 3
    snap["signals"]["pending_oldest_sec"] = 1200
    snap["api_rate_limit"] = {"status": "limited", "seconds_until_available": 30}
    issues = evaluate_issues(snap)
    levels = {i["key"]: i["level"] for i in issues}
    assert levels == {
        "position.drift": "warn",
        "signal.pending_backlog": "warn",
        "api.rate_limited": "warn",
    }
    assert "삼성전자" in next(i for i in issues if i["key"] == "position.drift")["message"]
    head = summarize(issues)
    assert head["ok"] is True and head["level"] == "warn"


def test_backlog_below_threshold_is_ignored():
    snap = _healthy_snapshot()
    snap["signals"]["pending_old_count"] = 2
    assert evaluate_issues(snap) == []


def test_daily_halt_is_info_with_dated_key():
    snap = _healthy_snapshot()
    snap["daily_halt_reason"] = "일일 손실 한도 도달"
    issues = evaluate_issues(snap)
    assert len(issues) == 1
    assert issues[0]["level"] == "info"
    assert issues[0]["key"].startswith("ops.daily_halt.")
    assert summarize(issues)["ok"] is True
