import json

from utils.datetime_kst import kst_today
from utils.ops_alert import OpsAlertDispatcher, format_alert_text


def _issue(key="engine.stale.stop_loss", level="critical", grace=60, cooldown=600):
    return {
        "key": key,
        "level": level,
        "message": f"{key} 발생",
        "grace_sec": grace,
        "cooldown_sec": cooldown,
        "notify": True,
    }


class _Sink:
    def __init__(self):
        self.calls = []

    def __call__(self, level, key, message):
        self.calls.append((level, key, message))


def test_alert_waits_for_grace_then_respects_cooldown():
    d = OpsAlertDispatcher(state_file=None)
    sink = _Sink()
    t0 = 1_000_000.0

    assert d.process([_issue()], sink, now=t0) == []
    assert d.process([_issue()], sink, now=t0 + 30) == []
    sent = d.process([_issue()], sink, now=t0 + 61)
    assert [s["key"] for s in sent] == ["engine.stale.stop_loss"]

    # 쿨다운(600초) 내 재발송 없음
    assert d.process([_issue()], sink, now=t0 + 300) == []
    assert len(sink.calls) == 1
    # 쿨다운 경과 후 재알림
    assert len(d.process([_issue()], sink, now=t0 + 61 + 601)) == 1
    assert len(sink.calls) == 2


def test_transient_issue_shorter_than_grace_never_alerts():
    d = OpsAlertDispatcher(state_file=None)
    sink = _Sink()
    d.process([_issue()], sink, now=0)
    d.process([], sink, now=30)
    d.process([_issue()], sink, now=60)
    assert sink.calls == []


def test_recovery_sent_once_after_alerted_issue_clears():
    d = OpsAlertDispatcher(state_file=None)
    sink = _Sink()
    d.process([_issue(grace=0)], sink, now=0)
    sent = d.process([], sink, now=90)
    assert [s["level"] for s in sent] == ["recovered"]
    assert d.process([], sink, now=180) == []
    assert [c[0] for c in sink.calls] == ["critical", "recovered"]


def test_unalerted_issue_clears_silently():
    d = OpsAlertDispatcher(state_file=None)
    sink = _Sink()
    d.process([_issue(grace=300)], sink, now=0)
    assert d.process([], sink, now=60) == []
    assert sink.calls == []


def test_daily_halt_key_sent_once_per_day_without_recovery():
    d = OpsAlertDispatcher(state_file=None)
    sink = _Sink()
    key = f"ops.daily_halt.{kst_today().isoformat()}"
    issue = _issue(key=key, level="info", grace=0, cooldown=24 * 3600)
    d.process([issue], sink, now=0)
    d.process([], sink, now=60)
    d.process([issue], sink, now=120)
    assert [c[0] for c in sink.calls] == ["info"]


def test_failed_send_is_retried_next_cycle():
    d = OpsAlertDispatcher(state_file=None)
    calls = []

    def flaky(level, key, message):
        calls.append(key)
        if len(calls) == 1:
            raise RuntimeError("telegram down")

    assert d.process([_issue(grace=0)], flaky, now=0) == []
    assert len(d.process([_issue(grace=0)], flaky, now=90)) == 1
    assert len(calls) == 2


def test_state_persists_across_restart(tmp_path):
    path = tmp_path / "state.json"
    sink = _Sink()
    d1 = OpsAlertDispatcher(state_file=str(path))
    d1.process([_issue(grace=0)], sink, now=0)
    assert json.loads(path.read_text(encoding="utf-8"))["state"]

    d2 = OpsAlertDispatcher(state_file=str(path))
    assert d2.process([_issue(grace=0)], sink, now=60) == []
    assert len(sink.calls) == 1
    assert d2.recent and d2.recent[0]["key"] == "engine.stale.stop_loss"


def test_format_alert_text_has_ops_header():
    text = format_alert_text("critical", "손절/동기화 사이클 지연")
    assert text.startswith("🛠 Stocke · Ops 🚨 장애")
    assert "손절/동기화 사이클 지연" in text
