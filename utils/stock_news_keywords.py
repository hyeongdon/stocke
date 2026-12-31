"""뉴스 키워드 유니버스와 일별 집계."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.models import (
    FundamentalSnapshot,
    KeywordDailyStat,
    PendingBuySignal,
    TagArticle,
    TagArticleKeywordEdge,
    ThemeTag,
    ThemeTagEdge,
)
from utils.datetime_kst import utc_now_naive

THEME_UNIVERSE_SOURCES = ("naver_theme", "kiwoom_theme", "alphasquare_theme")
MIN_HEALTHY_NAVER_THEMES = 200


def norm_stock_code(code: str) -> str:
    s = str(code or "").replace("A", "").strip()
    if not s:
        return ""
    return s.zfill(6)


def safe_text(v: object) -> str:
    s = "" if v is None else str(v)
    s = s.replace("<b>", "").replace("</b>", "").replace("&quot;", '"').replace("&amp;", "&")
    return s.strip()


def source_biz_date(session: Session, source: str, biz: date) -> Optional[date]:
    today_n = int(
        session.query(func.count(ThemeTagEdge.id))
        .filter(ThemeTagEdge.source == source, ThemeTagEdge.biz_date == biz)
        .scalar()
        or 0
    )
    if source == "naver_theme":
        theme_n = int(
            session.query(func.count(func.distinct(ThemeTagEdge.tag_id)))
            .filter(ThemeTagEdge.source == source, ThemeTagEdge.biz_date == biz)
            .scalar()
            or 0
        )
        if today_n > 0 and theme_n >= MIN_HEALTHY_NAVER_THEMES:
            return biz
        latest_healthy = None
        for use_biz, n_themes in (
            session.query(
                ThemeTagEdge.biz_date,
                func.count(func.distinct(ThemeTagEdge.tag_id)),
            )
            .filter(
                ThemeTagEdge.source == source,
                ThemeTagEdge.biz_date.isnot(None),
            )
            .group_by(ThemeTagEdge.biz_date)
            .order_by(ThemeTagEdge.biz_date.desc())
            .all()
        ):
            if int(n_themes or 0) >= MIN_HEALTHY_NAVER_THEMES:
                latest_healthy = use_biz
                break
        return latest_healthy
    if today_n > 0:
        return biz
    return (
        session.query(func.max(ThemeTagEdge.biz_date))
        .filter(
            ThemeTagEdge.source == source,
            ThemeTagEdge.biz_date.isnot(None),
        )
        .scalar()
    )


def load_theme_universe(session: Session, biz: date) -> Tuple[List[Dict], Optional[date]]:
    """네이버·키움·알파스퀘어 편입 합집합. 네이버가 부실하면 나머지 소스를 쓴다."""
    rows = []
    used_dates: List[date] = []
    leaders: set[str] = set()
    for source in THEME_UNIVERSE_SOURCES:
        use_biz = source_biz_date(session, source, biz)
        if not use_biz:
            continue
        used_dates.append(use_biz)
        part = (
            session.query(
                ThemeTagEdge.stock_code,
                ThemeTagEdge.stock_name,
                ThemeTagEdge.role,
            )
            .filter(
                ThemeTagEdge.source == source,
                ThemeTagEdge.biz_date == use_biz,
            )
            .all()
        )
        for code_raw, name_raw, role in part:
            rows.append((code_raw, name_raw, role))

    by_code: Dict[str, Dict] = {}
    for code_raw, name_raw, role in rows:
        code = norm_stock_code(code_raw)
        name = safe_text(name_raw) or code
        if not code:
            continue
        if code not in by_code:
            by_code[code] = {"stock_code": code, "stock_name": name}
        if str(role or "") == "leader":
            leaders.add(code)

    if not by_code:
        return [], None

    candidate_codes = {
        norm_stock_code(code)
        for (code,) in session.query(PendingBuySignal.stock_code)
        .filter(PendingBuySignal.detected_date == biz)
        .distinct()
        .all()
        if code
    }

    latest_fund = session.query(func.max(FundamentalSnapshot.as_of_date)).scalar()
    trade_rank: Dict[str, float] = {}
    if latest_fund:
        for code_raw, tv in (
            session.query(FundamentalSnapshot.stock_code, FundamentalSnapshot.trading_value)
            .filter(FundamentalSnapshot.as_of_date == latest_fund)
            .all()
        ):
            code = norm_stock_code(code_raw)
            if code:
                trade_rank[code] = float(tv or 0)

    def _priority(item: Dict) -> tuple:
        code = item["stock_code"]
        return (
            0 if code in candidate_codes else 1,
            0 if code in leaders else 1,
            -trade_rank.get(code, 0.0),
            code,
        )

    out = sorted(by_code.values(), key=_priority)
    edge_biz = max(used_dates) if used_dates else None
    return out, edge_biz


def rebuild_news_keyword_daily_stats(session: Session, biz: date, *, top_n: int = 50) -> int:
    """당일 뉴스 기사 키워드를 burst 순으로 keyword_daily_stats에 기록."""
    daily_rows = (
        session.query(
            ThemeTag.name_ko.label("keyword"),
            func.coalesce(func.sum(TagArticleKeywordEdge.weight), 0).label("mention_count"),
            func.coalesce(func.count(func.distinct(TagArticle.stock_code)), 0).label("stock_count"),
        )
        .join(TagArticleKeywordEdge, TagArticleKeywordEdge.tag_id == ThemeTag.id)
        .join(TagArticle, TagArticle.id == TagArticleKeywordEdge.article_id)
        .filter(ThemeTag.tag_type == "news_keyword")
        .filter(TagArticle.source == "naver_news")
        .filter(TagArticle.biz_date == biz)
        .group_by(ThemeTag.id, ThemeTag.name_ko)
        .all()
    )

    lookback_start = biz - timedelta(days=10)
    hist_rows = (
        session.query(
            KeywordDailyStat.keyword,
            func.avg(KeywordDailyStat.mention_count),
        )
        .filter(
            KeywordDailyStat.source == "news_title",
            KeywordDailyStat.biz_date < biz,
            KeywordDailyStat.biz_date >= lookback_start,
        )
        .group_by(KeywordDailyStat.keyword)
        .all()
    )
    avg_map = {str(k): float(v or 0) for k, v in hist_rows}

    prev_date = (
        session.query(func.max(KeywordDailyStat.biz_date))
        .filter(
            KeywordDailyStat.biz_date < biz,
            KeywordDailyStat.source == "news_title",
        )
        .scalar()
    )
    prev_map = {}
    if prev_date:
        for row in (
            session.query(KeywordDailyStat)
            .filter(
                KeywordDailyStat.biz_date == prev_date,
                KeywordDailyStat.source == "news_title",
            )
            .all()
        ):
            prev_map[row.keyword] = int(row.mention_count or 0)

    ranked = []
    for r in daily_rows:
        keyword = str(r.keyword or "").strip()
        if not keyword or keyword == "__empty__":
            continue
        cnt = int(r.mention_count or 0)
        stock_count = int(r.stock_count or 0)
        if cnt < 2 and stock_count < 2:
            continue
        avg7 = float(avg_map.get(keyword) or 0)
        burst = (cnt + 1.0) / (avg7 + 1.0)
        ranked.append((burst, stock_count, cnt, keyword))
    ranked.sort(reverse=True)
    ranked = ranked[: max(1, int(top_n))]

    session.query(KeywordDailyStat).filter(KeywordDailyStat.biz_date == biz).delete(
        synchronize_session=False
    )

    written = 0
    for burst, stock_count, cnt, keyword in ranked:
        prev_cnt = int(prev_map.get(keyword) or 0)
        delta = cnt - prev_cnt
        trend = "new" if prev_cnt == 0 else ("up" if delta > 0 else ("down" if delta < 0 else "flat"))
        session.add(
            KeywordDailyStat(
                keyword=keyword,
                biz_date=biz,
                mention_count=cnt,
                stock_count=stock_count,
                delta_vs_prev=delta,
                trend_label=trend,
                source="news_title",
                updated_at=utc_now_naive(),
            )
        )
        written += 1
    return written
