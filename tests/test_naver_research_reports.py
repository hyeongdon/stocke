"""네이버 종목 리서치 보고서 크롤러 테스트."""
import unittest
from datetime import date, timedelta
from unittest.mock import patch

import requests

from utils.naver_research_reports import (
    NaverResearchError,
    fetch_research_reports,
)


class NaverResearchReportsTests(unittest.TestCase):
    def setUp(self):
        from utils import naver_research_reports
        naver_research_reports._CACHE.clear()

    def test_fetch_reports_filters_to_stock_and_latest_year(self):
        today = date(2026, 12, 4)
        within_year = (today - timedelta(days=30)).isoformat()
        older = (today - timedelta(days=366)).isoformat()
        calls = []

        class Response:
            def __init__(self, payload):
                self.payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        def fake_get(url, *, params, **kwargs):
            calls.append(params.copy())
            if params["index"] == 0:
                return Response({
                    "totalCount": "100",
                    "hasNext": True,
                    "items": [
                        {
                            "nid": "123",
                            "itemCode": "005930",
                            "title": "실적 전망",
                            "brokerName": "테스트증권",
                            "writeDate": within_year,
                        },
                        {
                            "nid": "456",
                            "itemCode": "000660",
                            "title": "다른 종목",
                            "brokerName": "테스트증권",
                            "writeDate": within_year,
                        },
                    ],
                })
            return Response({
                "totalCount": "100",
                "hasNext": True,
                "items": [{
                    "nid": "789",
                    "itemCode": "005930",
                    "title": "지난해 자료",
                    "brokerName": "테스트증권",
                    "writeDate": older,
                }],
            })

        with patch("utils.naver_research_reports.kst_today", return_value=today), patch(
            "utils.naver_research_reports.requests.get",
            side_effect=fake_get,
        ):
            result = fetch_research_reports("A005930")

        self.assertEqual(len(result["reports"]), 1)
        self.assertEqual(result["from_date"], (today - timedelta(days=365)).isoformat())
        self.assertEqual(result["to_date"], today.isoformat())
        self.assertEqual(result["reports"][0]["title"], "실적 전망")
        self.assertEqual(result["reports"][0]["url"], "https://stock.naver.com/research/company/123")
        self.assertEqual(calls, [
            {"index": 0, "size": 50, "itemCodes": "005930"},
            {"index": 1, "size": 50, "itemCodes": "005930"},
        ])

    def test_invalid_stock_code_is_rejected(self):
        with self.assertRaises(ValueError):
            fetch_research_reports("ABC")

    def test_naver_failure_is_reported(self):
        with patch(
            "utils.naver_research_reports.requests.get",
            side_effect=requests.Timeout("timed out"),
        ):
            with self.assertRaises(NaverResearchError):
                fetch_research_reports("005930")


if __name__ == "__main__":
    unittest.main()
