"""네이버 스냅샷은 검증 전에 당일 엣지를 지우지 않는다."""
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import ThemeTag, ThemeTagEdge
from utils import theme_map_store as store


@pytest.fixture
def theme_db(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    ThemeTag.__table__.create(bind=engine)
    ThemeTagEdge.__table__.create(bind=engine)
    session = sessionmaker(bind=engine)()
    monkeypatch.setattr(store, "kst_today", lambda: date(2026, 12, 30))
    monkeypatch.setattr(
        store,
        "compute_theme_scores_for_date",
        lambda session, biz_date=None: {"ok": True, "scores_written": 0, "stocks": 0},
    )
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed_today_naver(session):
    tag = ThemeTag(
        tag_key="theme_keep",
        name_ko="원전",
        tag_type="theme",
        source="naver_theme",
        created_at=datetime(2026, 12, 30),
        updated_at=datetime(2026, 12, 30),
    )
    session.add(tag)
    session.flush()
    session.add(
        ThemeTagEdge(
            stock_code="034020",
            stock_name="두산에너빌리티",
            tag_id=tag.id,
            source="naver_theme",
            biz_date=date(2026, 12, 30),
            observed_at=datetime(2026, 12, 30, 13, 0, 0),
        )
    )
    session.commit()


def test_refresh_rejects_one_theme_and_keeps_existing_snapshot(theme_db, monkeypatch):
    _seed_today_naver(theme_db)
    monkeypatch.setattr(
        store,
        "crawl_theme_list",
        lambda limit=0: [{"theme_no": "fb_ai", "theme_name": "AI반도체"}],
    )
    monkeypatch.setattr(
        store,
        "crawl_theme_detail",
        lambda theme_no: {
            "stocks": [
                {"stock_code": "005930", "stock_name": "삼성전자"},
                {"stock_code": "000660", "stock_name": "SK하이닉스"},
                {"stock_code": "012450", "stock_name": "한화에어로스페이스"},
            ]
        },
    )

    result = store.refresh_theme_mapping_snapshot(
        theme_db,
        top_n=0,
        include_kiwoom=False,
        include_alphasquare=False,
    )
    assert result["ok"] is False
    assert result["naver_ok"] is False
    kept = theme_db.query(ThemeTagEdge).filter(ThemeTagEdge.source == "naver_theme").all()
    assert len(kept) == 1
    assert kept[0].stock_code == "034020"
