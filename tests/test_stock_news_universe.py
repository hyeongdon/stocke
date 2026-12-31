"""뉴스 유니버스·키워드 집계 — 운영 DB를 쓰지 않는다."""
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import (
    FundamentalSnapshot,
    KeywordDailyStat,
    PendingBuySignal,
    TagArticle,
    TagArticleKeywordEdge,
    ThemeTag,
    ThemeTagEdge,
)
from utils.stock_news_keywords import load_theme_universe, rebuild_news_keyword_daily_stats


@pytest.fixture
def news_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in (
        ThemeTag.__table__,
        ThemeTagEdge.__table__,
        TagArticle.__table__,
        TagArticleKeywordEdge.__table__,
        KeywordDailyStat.__table__,
        PendingBuySignal.__table__,
        FundamentalSnapshot.__table__,
    ):
        table.create(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _tag(session, key, name, source="naver_theme"):
    row = ThemeTag(
        tag_key=key,
        name_ko=name,
        tag_type="theme" if source != "news_title" else "news_keyword",
        source=source,
        created_at=datetime(2026, 12, 30),
        updated_at=datetime(2026, 12, 30),
    )
    session.add(row)
    session.flush()
    return row


def _edge(session, tag, code, name, source, biz, role="member"):
    session.add(
        ThemeTagEdge(
            stock_code=code,
            stock_name=name,
            tag_id=tag.id,
            source=source,
            role=role,
            weight=1.0,
            biz_date=biz,
            observed_at=datetime(2026, 12, 30, 13, 0, 0),
        )
    )


def test_unhealthy_naver_falls_back_to_kiwoom_and_alphasquare(news_db):
    biz = date(2026, 12, 30)
    healthy = date(2026, 9, 10)
    naver_today = _tag(news_db, "theme_fb", "AI반도체")
    _edge(news_db, naver_today, "005930", "삼성전자", "naver_theme", biz)
    _edge(news_db, naver_today, "000660", "SK하이닉스", "naver_theme", biz)
    _edge(news_db, naver_today, "012450", "한화에어로스페이스", "naver_theme", biz)

    naver_old = _tag(news_db, "theme_old", "원전")
    _edge(news_db, naver_old, "034020", "두산에너빌리티", "naver_theme", healthy)

    kiwoom = _tag(news_db, "kiwoom_1", "원전", source="kiwoom_theme")
    _edge(news_db, kiwoom, "034020", "두산에너빌리티", "kiwoom_theme", biz, role="leader")
    alphasq = _tag(news_db, "as_1", "HBM", source="alphasquare_theme")
    _edge(news_db, alphasq, "000660", "SK하이닉스", "alphasquare_theme", biz)

    news_db.add(
        PendingBuySignal(
            condition_id=1,
            stock_code="000660",
            stock_name="SK하이닉스",
            detected_at=datetime(2026, 12, 30, 10, 0, 0),
            detected_date=biz,
        )
    )
    news_db.add(
        FundamentalSnapshot(
            stock_code="034020",
            stock_name="두산에너빌리티",
            as_of_date=biz,
            trading_value=9000,
        )
    )
    news_db.commit()

    rows, used = load_theme_universe(news_db, biz)
    codes = [r["stock_code"] for r in rows]
    assert "005930" not in codes
    assert codes[0] == "000660"
    assert "034020" in codes
    assert used == biz


def test_rebuild_keeps_news_keywords_and_drops_theme_name(news_db):
    biz = date(2026, 12, 30)
    prev = date(2026, 12, 29)
    hbm = ThemeTag(
        tag_key="kw_hbm",
        name_ko="HBM",
        tag_type="news_keyword",
        source="news_title",
        created_at=datetime(2026, 12, 30),
        updated_at=datetime(2026, 12, 30),
    )
    noise = ThemeTag(
        tag_key="kw_once",
        name_ko="일회성",
        tag_type="news_keyword",
        source="news_title",
        created_at=datetime(2026, 12, 30),
        updated_at=datetime(2026, 12, 30),
    )
    news_db.add_all([hbm, noise])
    news_db.flush()

    articles = []
    for i, code in enumerate(("005930", "000660")):
        art = TagArticle(
            source="naver_news",
            biz_date=biz,
            collected_at=datetime(2026, 12, 30, 16, 0, 0),
            title=f"HBM 수요 {i}",
            url=f"https://example.test/{i}",
            stock_code=code,
            stock_name=code,
        )
        news_db.add(art)
        news_db.flush()
        articles.append(art)
        news_db.add(
            TagArticleKeywordEdge(
                article_id=art.id,
                tag_id=hbm.id,
                source="news_title",
                weight=1.0,
                observed_at=datetime(2026, 12, 30, 16, 0, 0),
            )
        )
    once = TagArticle(
        source="naver_news",
        biz_date=biz,
        collected_at=datetime(2026, 12, 30, 16, 0, 0),
        title="일회성 기사",
        url="https://example.test/once",
        stock_code="005930",
        stock_name="삼성전자",
    )
    news_db.add(once)
    news_db.flush()
    news_db.add(
        TagArticleKeywordEdge(
            article_id=once.id,
            tag_id=noise.id,
            source="news_title",
            weight=1.0,
            observed_at=datetime(2026, 12, 30, 16, 0, 0),
        )
    )
    news_db.add(
        KeywordDailyStat(
            keyword="ai반도체",
            biz_date=biz,
            mention_count=1,
            stock_count=3,
            delta_vs_prev=0,
            trend_label="flat",
            source="theme_name",
            updated_at=datetime(2026, 12, 30, 22, 0, 0),
        )
    )
    news_db.add(
        KeywordDailyStat(
            keyword="HBM",
            biz_date=prev,
            mention_count=1,
            stock_count=1,
            delta_vs_prev=0,
            trend_label="new",
            source="news_title",
            updated_at=datetime(2026, 12, 29, 22, 0, 0),
        )
    )
    news_db.commit()

    written = rebuild_news_keyword_daily_stats(news_db, biz)
    news_db.commit()
    rows = news_db.query(KeywordDailyStat).filter(KeywordDailyStat.biz_date == biz).all()
    assert written == 1
    assert len(rows) == 1
    assert rows[0].keyword == "HBM"
    assert rows[0].source == "news_title"
    assert rows[0].mention_count == 2
    assert rows[0].stock_count == 2
    assert rows[0].trend_label == "up"
    assert rows[0].delta_vs_prev == 1
