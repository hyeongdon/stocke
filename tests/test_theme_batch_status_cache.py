"""테마 배치 현황 캐시 — 반복 조회가 DB 집계를 다시 하지 않게 한다."""
from utils import theme_map_store as store


def setup_function():
    store.clear_theme_batch_status_cache()


def test_theme_batch_status_uses_cache(monkeypatch):
    calls = {"n": 0}

    def fake_compute(session):
        calls["n"] += 1
        return {"ok": True, "n": calls["n"], "stock_news_progress": {"running": False}}

    monkeypatch.setattr(store, "_compute_theme_batch_status", fake_compute)
    first = store.get_theme_batch_status(session=None)
    second = store.get_theme_batch_status(session=None)
    assert first["n"] == 1
    assert second["n"] == 1
    assert calls["n"] == 1


def test_theme_batch_status_cache_expires(monkeypatch):
    calls = {"n": 0}

    def fake_compute(session):
        calls["n"] += 1
        return {"n": calls["n"], "stock_news_progress": {"running": False}}

    monkeypatch.setattr(store, "_compute_theme_batch_status", fake_compute)
    monkeypatch.setattr(store, "_THEME_BATCH_STATUS_TTL_SEC", 0.0)
    store.get_theme_batch_status(session=None)
    store.get_theme_batch_status(session=None)
    assert calls["n"] == 2
