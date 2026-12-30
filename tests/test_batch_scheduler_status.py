"""배치 스케줄러 상태 조회 — 알려진 작업만 조회하고 캐시한다."""
from utils import batch_scheduler_status as sched


def setup_function():
    sched._SCHEDULER_CACHE["at"] = 0.0
    sched._SCHEDULER_CACHE["tasks"] = {}
    sched._PROCESS_CACHE["at"] = 0.0
    sched._PROCESS_CACHE["lines"] = []


def test_query_known_tasks_does_not_scan_all_schtasks(monkeypatch):
    calls = []

    def fake_run(cmd, timeout=60.0):
        calls.append(list(cmd))
        if cmd[:2] == ["schtasks", "/Query"] and "/TN" in cmd:
            name = cmd[cmd.index("/TN") + 1]
            return f'"{name}","2026-12-31 08:00:00","Ready"'
        if cmd[:2] == ["schtasks", "/Query"] and "/TN" not in cmd:
            raise AssertionError("전체 schtasks 조회를 하면 안 됩니다")
        return ""

    monkeypatch.setattr(sched, "_run_cmd", fake_run)
    monkeypatch.setattr(sched, "_run_powershell", lambda script, timeout=15.0: "")

    tasks = sched._query_all_stocke_tasks(force_refresh=True)
    known = {b["task_name"] for b in sched.KNOWN_BATCHES}
    assert known.issubset(tasks)
    assert all(tasks[name]["registered"] is True for name in known)
    assert all("/TN" in cmd for cmd in calls)
    assert not any(cmd == ["schtasks", "/Query", "/FO", "CSV"] for cmd in calls)


def test_scheduler_cache_reuses_previous_query(monkeypatch):
    calls = {"n": 0}

    def fake_run(cmd, timeout=60.0):
        calls["n"] += 1
        name = cmd[cmd.index("/TN") + 1]
        return f'"{name}","N/A","Ready"'

    monkeypatch.setattr(sched, "_run_cmd", fake_run)
    monkeypatch.setattr(sched, "_run_powershell", lambda script, timeout=15.0: "")

    first = sched._query_all_stocke_tasks(force_refresh=True)
    after_first = calls["n"]
    second = sched._query_all_stocke_tasks()
    assert first == second
    assert calls["n"] == after_first


def test_process_lines_are_cached(monkeypatch):
    calls = {"n": 0}

    def fake_ps(script, timeout=15.0):
        calls["n"] += 1
        return '["python.exe scripts\\\\theme_mart_batch.py"]'

    monkeypatch.setattr(sched, "_run_powershell", fake_ps)
    first = sched._running_process_lines()
    second = sched._running_process_lines()
    assert first == second
    assert calls["n"] == 1
    assert "theme_mart_batch.py" in first[0]
