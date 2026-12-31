"""테마 점수 엔진 — 배치 계산 단위 테스트."""

from utils.theme_score_engine import (
    _market_cohesion_from_cache,
    _news_rel_score,
    _score_tier,
    _theme_keyword_set,
)


def test_news_rel_score_exact_and_partial():
    theme_kw = {"반도체", "hbm"}
    assert _news_rel_score(theme_kw, {"반도체": 2.0}) > 0
    assert _news_rel_score(theme_kw, {"hbm장비": 1.0}) > 0
    assert _news_rel_score(theme_kw, {"조선": 1.0}) == 0.0


def test_market_cohesion_uses_peer_overlap():
    score = _market_cohesion_from_cache(
        "005930",
        1,
        {"반도체": 1.0, "hbm": 1.0},
        peers_by_tag={1: ["005930", "000660", "035420"]},
        stock_kw_cache={
            "005930": {"반도체": 1.0, "hbm": 1.0},
            "000660": {"반도체": 1.0},
            "035420": {"광고": 1.0},
        },
        keyword_mentions={},
        theme_name="반도체",
    )
    assert 0 < score <= 1.0


def test_market_cohesion_fallback_mention():
    score = _market_cohesion_from_cache(
        "005930",
        1,
        {},
        peers_by_tag={1: ["005930"]},
        stock_kw_cache={},
        keyword_mentions={"반도체": 25},
        theme_name="반도체",
    )
    assert score == 0.5


def test_old_news_title_edges_are_excluded_from_news_keywords():
    from datetime import date, datetime

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from core.models import TagArticle, TagArticleKeywordEdge, ThemeTag, ThemeTagEdge
    from utils.theme_score_engine import _bulk_stock_news_keywords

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
    ):
        table.create(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        tag = ThemeTag(
            tag_key="kw_hbm",
            name_ko="HBM",
            tag_type="news_keyword",
            source="news_title",
            created_at=datetime(2026, 8, 24),
            updated_at=datetime(2026, 8, 24),
        )
        session.add(tag)
        session.flush()
        session.add(
            ThemeTagEdge(
                stock_code="005930",
                stock_name="삼성전자",
                tag_id=tag.id,
                source="news_title",
                biz_date=None,
                weight=3.0,
                observed_at=datetime(2026, 8, 24, 16, 0, 0),
            )
        )
        session.add(
            ThemeTagEdge(
                stock_code="005930",
                stock_name="삼성전자",
                tag_id=tag.id,
                source="news_title",
                biz_date=date(2026, 8, 24),
                weight=3.0,
                observed_at=datetime(2026, 8, 24, 16, 0, 1),
            )
        )
        art = TagArticle(
            source="naver_news",
            biz_date=date(2026, 8, 24),
            collected_at=datetime(2026, 8, 24, 16, 0, 0),
            title="HBM 기사",
            url="https://example.test/old",
            stock_code="005930",
            stock_name="삼성전자",
        )
        session.add(art)
        session.flush()
        session.add(
            TagArticleKeywordEdge(
                article_id=art.id,
                tag_id=tag.id,
                source="news_title",
                weight=2.0,
                observed_at=datetime(2026, 8, 24, 16, 0, 0),
            )
        )
        session.commit()
        got = _bulk_stock_news_keywords(session, ["005930"], date(2026, 12, 30))
        assert got.get("005930") in ({}, None) or "hbm" not in got.get("005930", {})
    finally:
        session.close()
        engine.dispose()


def test_theme_keyword_set_and_tier():
    kws = _theme_keyword_set("AI / 반도체", {})
    assert "ai" in kws
    assert "반도체" in kws
    assert _score_tier(0.85) == "core"
    assert _score_tier(0.55) == "related"
