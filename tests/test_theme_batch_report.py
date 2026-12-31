import unittest
from datetime import date

from notifications.theme_batch_report import (
    collect_theme_batch_report_stats,
    format_theme_batch_report_html,
    format_theme_batch_report_text,
)


class _FakeKw:
    def __init__(self, keyword, mention_count, stock_count, delta, trend):
        self.keyword = keyword
        self.mention_count = mention_count
        self.stock_count = stock_count
        self.delta_vs_prev = delta
        self.trend_label = trend


class ThemeBatchReportFormatTests(unittest.TestCase):
    def test_format_includes_tables_and_warnings(self):
        stats = {
            "ok": True,
            "biz_date": "2026-07-21",
            "prev_biz_date": "2026-07-20",
            "duration_sec": 2912.4,
            "today": {
                "themes": 266,
                "edges": 6421,
                "keywords": 50,
                "scores": 6840,
                "stocks": 2342,
                "scores_ok": True,
                "kiwoom_themes": 180,
                "kiwoom_edges": 5100,
                "kiwoom_api_calls": 185,
                "alphasquare_themes": 454,
                "alphasquare_edges": 9200,
                "alphasquare_api_calls": 455,
            },
            "prev": {
                "edges": 6425,
                "keywords": 50,
                "scores": 6844,
                "stocks": 2342,
                "kiwoom_edges": 5080,
                "alphasquare_edges": 9100,
            },
            "top_keywords": [
                {
                    "keyword": "반도체",
                    "mention_count": 40,
                    "stock_count": 120,
                    "delta": 3,
                    "trend": "up",
                },
                {
                    "keyword": "원전",
                    "mention_count": 22,
                    "stock_count": 45,
                    "delta": 0,
                    "trend": "flat",
                },
            ],
            "rising": [{"keyword": "반도체", "delta": 3, "mention_count": 40}],
            "newcomers": [{"keyword": "SMR", "mention_count": 8, "stock_count": 12}],
            "falling": [{"keyword": "바이오", "delta": -4, "mention_count": 10}],
            "warnings": [],
            "error": None,
        }
        html = format_theme_batch_report_html(stats)
        self.assertIn("테마/키워드 배치 일일 리포트", html)
        self.assertIn("<pre>", html)
        self.assertIn("반도체", html)
        self.assertIn("특이사항 없음", html)
        text = format_theme_batch_report_text(stats)
        self.assertIn("편입(N)", text)
        self.assertIn("편입(K)", text)
        self.assertIn("편입(AS)", text)
        self.assertNotIn("<pre>", text)

    def test_failure_status_in_html(self):
        stats = {
            "ok": False,
            "biz_date": "2026-07-21",
            "prev_biz_date": None,
            "duration_sec": 12,
            "today": {
                "themes": 0,
                "edges": 0,
                "keywords": 0,
                "scores": 0,
                "stocks": 0,
                "scores_ok": False,
            },
            "prev": {"edges": None, "keywords": None, "scores": None, "stocks": None},
            "top_keywords": [],
            "rising": [],
            "newcomers": [],
            "falling": [],
            "warnings": ["배치 실패: boom"],
            "error": "boom",
        }
        html = format_theme_batch_report_html(stats)
        self.assertIn("실패", html)
        self.assertIn("boom", html)


class ThemeBatchReportStatsTests(unittest.TestCase):
    def test_one_theme_snapshot_is_failure(self):
        from datetime import datetime

        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from core.models import KeywordDailyStat, ThemeScoreDaily, ThemeTag, ThemeTagEdge

        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        for table in (
            ThemeTag.__table__,
            ThemeTagEdge.__table__,
            KeywordDailyStat.__table__,
            ThemeScoreDaily.__table__,
        ):
            table.create(bind=engine)
        session = sessionmaker(bind=engine)()
        try:
            tag = ThemeTag(
                tag_key="theme_fb",
                name_ko="AI반도체",
                tag_type="theme",
                source="naver_theme",
                created_at=datetime(2026, 12, 30),
                updated_at=datetime(2026, 12, 30),
            )
            session.add(tag)
            session.flush()
            session.add(
                ThemeTagEdge(
                    stock_code="005930",
                    stock_name="삼성전자",
                    tag_id=tag.id,
                    source="naver_theme",
                    biz_date=date(2026, 12, 30),
                    observed_at=datetime(2026, 12, 30, 13, 0, 0),
                )
            )
            session.add(
                KeywordDailyStat(
                    keyword="ai반도체",
                    biz_date=date(2026, 12, 30),
                    mention_count=1,
                    stock_count=3,
                    delta_vs_prev=0,
                    trend_label="flat",
                    source="theme_name",
                    updated_at=datetime(2026, 12, 30, 22, 0, 0),
                )
            )
            session.commit()
            stats = collect_theme_batch_report_stats(
                session,
                {
                    "ok": True,
                    "themes": 1,
                    "edges": 1,
                    "keywords": 1,
                    "biz_date": "2026-12-30",
                    "scores": {"ok": True, "scores_written": 0, "stocks": 0},
                },
            )
            self.assertFalse(stats["ok"])
            self.assertTrue(any("테마 수 적음" in w for w in stats["warnings"]))
            self.assertTrue(any("테마명 키워드만" in w for w in stats["warnings"]))
            self.assertEqual(stats["top_keywords"], [])
        finally:
            session.close()
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
