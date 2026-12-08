import os
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock

from utils.datetime_kst import KST
import utils.market_indices as market_indices_mod
from utils.market_indices import (
    _CACHE,
    _HIST_CACHE,
    _INV_HIST_CACHE,
    _INV_TIME_CACHE,
    _YEAR_CACHE,
    _cached_year_closes,
    _closes_from_chart_rows,
    _downsample_closes,
    _with_live_tail,
    _with_year_closes,
    fetch_index_year_points,
    _downsample_investor_intraday,
    _fetch_investor_daily,
    _fetch_investor_intraday,
    _fetch_investor_trend,
    _fetch_central_bank_rates,
    _fetch_exchange_rates,
    _fetch_high_yield_spread,
    _fetch_oils,
    _fetch_vix,
    _fetch_vkospi,
    _merge_live_investor,
    _oil_index_on_date,
    _parse_investor_day_rows,
    _parse_investor_time_rows,
    _parse_signed_int,
    _parse_sise_json,
    clear_investor_snapshot_cache,
    fetch_market_indices,
    fetch_market_indices_for_date,
    investor_refresh_due,
    refresh_investor_flow_snapshot,
)


KR_JSON = """
[['날짜', '시가', '고가', '저가', '종가', '거래량', '외국인소진율'],
["20260813", 6773.92, 6895.63, 6748.13, 6813.34, 418947, 0.0],
["20260814", 6995.67, 7010.86, 6848.43, 6977.94, 332942, 0.0]
]
"""

KOSDAQ_JSON = """
[['날짜', '시가', '고가', '저가', '종가', '거래량', '외국인소진율'],
["20260813", 863.15, 870.96, 853.09, 861.37, 1, 0.0],
["20260814", 868.07, 879.29, 845.41, 864.65, 1, 0.0]
]
"""

NAS_ROWS = [
    {
        "symb": "NAS@IXIC",
        "xymd": "20260814",
        "open": 26631.34,
        "high": 26875.52,
        "low": 26612.85,
        "clos": 26803.03,
        "diff": 214.54,
        "rate": 0.81,
    },
]
DJI_ROWS = [
    {
        "symb": "DJI@DJI",
        "xymd": "20260814",
        "open": 53828.55,
        "high": 54049.14,
        "low": 53622.46,
        "clos": 53839.99,
        "diff": 69.72,
        "rate": 0.13,
    },
]


class MarketIndicesDateTests(unittest.TestCase):
    def setUp(self):
        _HIST_CACHE.clear()

    def test_parse_sise_json_closes(self):
        rows = _parse_sise_json(KR_JSON)
        self.assertEqual(rows[-1]["date"], "2026-08-14")
        self.assertAlmostEqual(rows[-1]["close"], 6977.94)
        self.assertAlmostEqual(rows[-1]["open"], 6995.67)

    @mock.patch("utils.market_indices.kst_today")
    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_for_date_uses_close_and_prev(self, mock_get, mock_today):
        mock_today.return_value = mock.Mock(isoformat=lambda: "2026-08-15")

        def _resp(url, **kwargs):
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            if "symbol=KOSPI" in url:
                r.text = KR_JSON
                r.json = mock.Mock(side_effect=AssertionError)
            elif "symbol=KOSDAQ" in url:
                r.text = KOSDAQ_JSON
            elif "NAS@IXIC" in url:
                r.text = ""
                r.json = mock.Mock(return_value=NAS_ROWS)
            elif "DJI@DJI" in url:
                r.text = ""
                r.json = mock.Mock(return_value=DJI_ROWS)
            else:
                raise AssertionError(url)
            return r

        mock_get.side_effect = _resp
        payload = fetch_market_indices_for_date("2026-08-14")
        self.assertEqual(payload["date"], "2026-08-14")
        self.assertEqual(payload["as_of"], "close")
        by_key = {x["key"]: x for x in payload["indices"]}
        kospi = by_key["kospi"]
        self.assertAlmostEqual(kospi["value"], 6977.94)
        self.assertAlmostEqual(kospi["change"], round(6977.94 - 6813.34, 2))
        self.assertAlmostEqual(kospi["open"], 6995.67)
        self.assertAlmostEqual(kospi["high"], 7010.86)
        self.assertAlmostEqual(kospi["low"], 6848.43)
        self.assertGreaterEqual(len(kospi["bars"]), 1)
        self.assertAlmostEqual(kospi["bars"][-1]["open"], 6995.67)
        self.assertFalse(kospi["closed"])
        self.assertAlmostEqual(by_key["nasdaq"]["value"], 26803.03)
        self.assertEqual(by_key["dow"]["label"], "다우")

    @mock.patch("utils.market_indices.kst_today")
    @mock.patch("utils.market_indices.requests.get")
    def test_closed_when_no_exact_bar(self, mock_get, mock_today):
        mock_today.return_value = mock.Mock(isoformat=lambda: "2026-08-16")

        def _resp(url, **kwargs):
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            if "siseJson" in url:
                r.text = KR_JSON
            else:
                r.json = mock.Mock(return_value=NAS_ROWS)
            return r

        mock_get.side_effect = _resp
        payload = fetch_market_indices_for_date("2026-08-15")
        self.assertTrue(all(x["closed"] for x in payload["indices"]))


TREND_KOSPI = {"bizdate": "20260818", "personalValue": "+7,414", "foreignValue": "+914", "institutionalValue": "-7,951"}
TREND_KOSDAQ = {"bizdate": "20260818", "personalValue": "+3,905", "foreignValue": "+366", "institutionalValue": "-4,177"}


def _time_page_html(rows):
    """rows: [(HH:MM, personal, foreign, institution), ...] → 네이버 시간별 표 HTML 모사."""
    trs = "".join(
        f"<tr><td>{t}</td>"
        f"<td>{p}</td><td>{f}</td><td>{i}</td>"
        f"<td>1</td><td>2</td><td>3</td><td>4</td><td>5</td><td>6</td><td>7</td></tr>"
        for t, p, f, i in rows
    )
    return f'<table class="type_1"><tr class="udline"><th rowspan="2">시간</th></tr>{trs}</table>'


def _day_page_html(rows):
    """rows: [(dot_date, personal, foreign, institution), ...] → 네이버 표 HTML 모사."""
    trs = "".join(
        f'<tr><td class="date2">{d}</td>'
        f'<td class="rate_up3">{p}</td><td class="rate_up3">{f}</td><td class="rate_down3">{i}</td>'
        f"<td>1</td><td>2</td><td>3</td><td>4</td><td>5</td><td>6</td><td>7</td></tr>"
        for d, p, f, i in rows
    )
    return f'<table class="type_1"><tr class="udline"><th rowspan="2">날짜</th></tr>{trs}</table>'


def _poll_payload(code):
    return {
        "result": {
            "areas": [
                {"datas": [{"cd": code, "nv": 697794, "cv": 2500, "cr": 0.36, "rf": "2", "ov": 695000, "hv": 700000, "lv": 690000}]}
            ]
        }
    }


class InvestorTrendTests(unittest.TestCase):
    def setUp(self):
        _CACHE["at"] = 0.0
        _CACHE["data"] = None
        _INV_HIST_CACHE.clear()
        _INV_TIME_CACHE.clear()
        self._snap_dir = tempfile.TemporaryDirectory()
        self._snap_path = os.path.join(self._snap_dir.name, "snap.json")
        self._idx_snap = os.path.join(self._snap_dir.name, "indices.json")
        self._path_patch = mock.patch("utils.market_indices.INV_SNAPSHOT_PATH", self._snap_path)
        self._idx_patch = mock.patch.object(market_indices_mod, "INDEX_SNAPSHOT_PATH", self._idx_snap)
        self._bg_patch = mock.patch.object(market_indices_mod, "_ALLOW_BACKGROUND", False)
        self._path_patch.start()
        self._idx_patch.start()
        self._bg_patch.start()
        clear_investor_snapshot_cache()

    def tearDown(self):
        self._bg_patch.stop()
        self._idx_patch.stop()
        self._path_patch.stop()
        clear_investor_snapshot_cache()
        self._snap_dir.cleanup()

    def test_parse_signed_int(self):
        self.assertEqual(_parse_signed_int("+7,414"), 7414)
        self.assertEqual(_parse_signed_int("-7,951"), -7951)
        self.assertIsNone(_parse_signed_int(""))
        self.assertIsNone(_parse_signed_int(None))
        self.assertIsNone(_parse_signed_int("abc"))

    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_investor_trend(self, mock_get):
        r = mock.Mock()
        r.raise_for_status = mock.Mock()
        r.json = mock.Mock(return_value=TREND_KOSPI)
        mock_get.return_value = r
        trend = _fetch_investor_trend("KOSPI")
        self.assertEqual(trend["foreign"], 914)
        self.assertEqual(trend["institution"], -7951)
        self.assertEqual(trend["personal"], 7414)
        self.assertEqual(trend["bizdate"], "2026-08-18")

    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_investor_trend_empty(self, mock_get):
        r = mock.Mock()
        r.raise_for_status = mock.Mock()
        r.json = mock.Mock(return_value={})
        mock_get.return_value = r
        self.assertIsNone(_fetch_investor_trend("KOSPI"))

    def test_parse_investor_day_rows(self):
        html = _day_page_html([
            ("26.08.18", "7,420", "914", "-7,951"),
            ("26.08.14", "-19,820", "30,387", "-10,298"),
        ])
        rows = _parse_investor_day_rows(html)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["date"], "2026-08-18")
        self.assertEqual(rows[0]["personal"], 7420)
        self.assertEqual(rows[0]["foreign"], 914)
        self.assertEqual(rows[0]["institution"], -7951)
        self.assertEqual(rows[1]["foreign"], 30387)

    def test_parse_investor_time_rows(self):
        html = _time_page_html([
            ("18:06", "7,420", "914", "-7,951"),
            ("14:22", "4,922", "2,707", "-7,113"),
        ])
        rows = _parse_investor_time_rows(html)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["time"], "18:06")
        self.assertEqual(rows[0]["foreign"], 914)
        self.assertEqual(rows[0]["institution"], -7951)
        self.assertEqual(rows[1]["time"], "14:22")
        self.assertEqual(rows[1]["foreign"], 2707)

    def test_downsample_keeps_first_last(self):
        rows = [{"time": f"{9 + i // 60:02d}:{i % 60:02d}", "foreign": i} for i in range(200)]
        out = _downsample_investor_intraday(rows, max_points=20)
        self.assertLessEqual(len(out), 20)
        self.assertEqual(out[0]["time"], rows[0]["time"])
        self.assertEqual(out[-1]["time"], rows[-1]["time"])
        self.assertEqual(out[-1]["foreign"], 199)

    @mock.patch("utils.market_indices.kst_today")
    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_investor_intraday_sorted(self, mock_get, mock_today):
        mock_today.return_value = mock.Mock(
            isoformat=lambda: "2026-08-18",
            strftime=lambda fmt: "20260818",
        )
        pages = {
            1: _time_page_html([
                ("18:06", "7420", "914", "-7951"),
                ("15:30", "7300", "1000", "-7800"),
            ]),
            2: _time_page_html([
                ("10:00", "200", "400", "-500"),
                ("09:01", "50", "80", "-90"),
            ]),
        }

        def _resp(url, **kwargs):
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            page = int(url.rsplit("page=", 1)[1])
            r.text = pages.get(page, "")
            return r

        mock_get.side_effect = _resp
        rows = _fetch_investor_intraday("KOSPI")
        self.assertEqual([r["time"] for r in rows], ["09:01", "10:00", "15:30", "18:06"])
        self.assertEqual(rows[-1]["institution"], -7951)
        called = [c.args[0] for c in mock_get.call_args_list]
        self.assertTrue(any("sosok=01" in u for u in called))
        mock_get.reset_mock()
        again = _fetch_investor_intraday("KOSPI")
        self.assertEqual(len(again), 4)
        mock_get.assert_not_called()

    @mock.patch("utils.market_indices.kst_today")
    @mock.patch("utils.market_indices.requests.get")
    def test_incomplete_intraday_uses_ttl_instead_of_full_recrawl(self, mock_get, mock_today):
        mock_today.return_value = mock.Mock(
            isoformat=lambda: "2026-08-18",
            strftime=lambda fmt: "20260818",
        )

        def _resp(url, **kwargs):
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            r.text = _time_page_html([("14:22", "4922", "2707", "-7113")])
            return r

        mock_get.side_effect = _resp
        rows = _fetch_investor_intraday("KOSPI")
        self.assertEqual([r["time"] for r in rows], ["14:22"])
        first_calls = mock_get.call_count
        self.assertGreater(first_calls, 0)
        self.assertLessEqual(first_calls, 6)
        mock_get.reset_mock()
        again = _fetch_investor_intraday("KOSPI")
        self.assertEqual(again, rows)
        mock_get.assert_not_called()

    def test_merge_live_investor_replaces_today(self):
        hist = [
            {"date": "2026-08-14", "personal": -19820, "foreign": 30387, "institution": -10298},
            {"date": "2026-08-18", "personal": 7420, "foreign": 914, "institution": -7951},
        ]
        live = {"bizdate": "2026-08-18", "personal": 7414, "foreign": 900, "institution": -7900}
        merged = _merge_live_investor(hist, live)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[-1]["foreign"], 900)

    def test_merge_live_investor_appends_new_day(self):
        hist = [{"date": "2026-08-14", "personal": 1, "foreign": 2, "institution": 3}]
        live = {"bizdate": "2026-08-18", "personal": 7414, "foreign": 914, "institution": -7951}
        merged = _merge_live_investor(hist, live)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[-1]["date"], "2026-08-18")

    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_investor_daily_sorted_deduped(self, mock_get):
        pages = {
            1: _day_page_html([
                ("26.08.18", "1", "10", "-10"),
                ("26.08.14", "2", "20", "-20"),
                ("26.08.13", "3", "30", "-30"),
                ("26.08.12", "4", "40", "-40"),
                ("26.08.11", "5", "50", "-50"),
            ]),
            2: _day_page_html([
                ("26.08.10", "6", "60", "-60"),
                ("26.08.07", "7", "70", "-70"),
                ("26.08.06", "8", "80", "-80"),
                ("26.08.05", "9", "90", "-90"),
                ("26.08.04", "10", "100", "-100"),
            ]),
            3: _day_page_html([
                ("26.08.03", "11", "110", "-110"),
                ("26.07.31", "12", "120", "-120"),
                ("26.07.30", "13", "130", "-130"),
                ("26.07.29", "14", "140", "-140"),
                ("26.07.28", "15", "150", "-150"),
            ]),
        }

        def _resp(url, **kwargs):
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            page = int(url.rsplit("page=", 1)[1])
            r.text = pages[page]
            return r

        mock_get.side_effect = _resp
        rows = _fetch_investor_daily("KOSDAQ", days=15)
        self.assertEqual(len(rows), 15)
        dates = [r["date"] for r in rows]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(rows[0]["date"], "2026-07-28")
        self.assertEqual(rows[-1]["date"], "2026-08-18")
        self.assertEqual(rows[-1]["institution"], -10)
        # sosok=02 for KOSDAQ
        called_urls = [c.args[0] for c in mock_get.call_args_list]
        self.assertTrue(all("sosok=02" in u for u in called_urls))
        # 캐시 히트: 두 번째 호출은 네트워크 없이
        mock_get.reset_mock()
        again = _fetch_investor_daily("KOSDAQ", days=15)
        self.assertEqual(len(again), 15)
        mock_get.assert_not_called()

    @mock.patch("utils.market_indices.kst_today")
    @mock.patch("utils.market_indices.requests.get")
    def test_live_indices_skip_investor_http(self, mock_get, mock_today):
        mock_today.return_value = mock.Mock(
            isoformat=lambda: "2026-08-18",
            strftime=lambda fmt: "20260818",
        )

        def _resp(url, **kwargs):
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            if "api/realtime" in url:
                code = url.rsplit(":", 1)[-1]
                r.json = mock.Mock(return_value=_poll_payload(code))
            elif "investorDealTrendTime" in url or "/trend" in url:
                raise AssertionError(url)
            else:
                r.text = ""
            return r

        mock_get.side_effect = _resp
        payload = fetch_market_indices(force=True)
        by_key = {x["key"]: x for x in payload["indices"]}
        self.assertIsNotNone(by_key["kospi"]["value"])
        self.assertNotIn("investor_intraday", by_key["kospi"])
        self.assertEqual(payload["investor_as_of"], "none")

    @mock.patch("utils.market_indices.kst_today")
    @mock.patch("utils.market_indices.requests.get")
    def test_live_indices_include_investor(self, mock_get, mock_today):
        mock_today.return_value = mock.Mock(
            isoformat=lambda: "2026-08-18",
            strftime=lambda fmt: "20260818",
        )

        def _resp(url, **kwargs):
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            if "api/realtime" in url:
                code = url.rsplit(":", 1)[-1]
                r.json = mock.Mock(return_value=_poll_payload(code))
            elif "index/KOSPI/trend" in url:
                r.json = mock.Mock(return_value=TREND_KOSPI)
            elif "index/KOSDAQ/trend" in url:
                r.json = mock.Mock(return_value=TREND_KOSDAQ)
            elif "investorDealTrendTime" in url:
                r.text = _time_page_html([
                    ("18:06", "7,420", "914", "-7,951"),
                    ("14:22", "4,922", "2,707", "-7,113"),
                    ("09:01", "120", "80", "-90"),
                ])
            elif "investorDealTrendDay" in url:
                r.text = _day_page_html([("26.08.14", "2", "20", "-20")])
            else:
                r.text = ""
            return r

        mock_get.side_effect = _resp
        snap = refresh_investor_flow_snapshot()
        self.assertEqual(snap["date"], "2026-08-18")
        payload = fetch_market_indices(force=True)
        by_key = {x["key"]: x for x in payload["indices"]}
        self.assertEqual(payload["investor_as_of"], "batch")
        self.assertEqual(by_key["kospi"]["investor"]["foreign"], 914)
        self.assertEqual(by_key["kospi"]["investor"]["institution"], -7951)
        self.assertEqual(by_key["kosdaq"]["investor"]["foreign"], 366)
        series = by_key["kospi"]["investor_intraday"]
        self.assertEqual([h["time"] for h in series], ["09:01", "14:22", "18:06"])
        self.assertEqual(series[0]["institution"], -90)
        self.assertEqual(series[-1]["institution"], -7951)
        self.assertEqual(series[-1]["foreign"], 914)

    @mock.patch("utils.market_indices.kst_today")
    @mock.patch("utils.market_indices.requests.get")
    def test_live_indices_survive_trend_failure(self, mock_get, mock_today):
        mock_today.return_value = mock.Mock(isoformat=lambda: "2026-08-18")

        def _resp(url, **kwargs):
            if "/trend" in url:
                raise RuntimeError("trend down")
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            if "api/realtime" in url:
                code = url.rsplit(":", 1)[-1]
                r.json = mock.Mock(return_value=_poll_payload(code))
            else:
                r.text = ""
            return r

        mock_get.side_effect = _resp
        payload = fetch_market_indices(force=True)
        by_key = {x["key"]: x for x in payload["indices"]}
        self.assertIsNone(by_key["kospi"].get("investor"))
        self.assertIsNotNone(by_key["kospi"]["value"])

    @mock.patch("utils.market_indices.is_krx_trading_day", return_value=True)
    def test_investor_refresh_due(self, _trading):
        now = datetime(2026, 8, 18, 10, 0, tzinfo=KST)
        self.assertTrue(investor_refresh_due(now))
        from utils.market_indices import _INV_SNAP
        _INV_SNAP["data"] = {
            "date": "2026-08-18",
            "at": time.time(),
            "markets": {},
        }
        self.assertFalse(investor_refresh_due(now))
        _INV_SNAP["data"]["at"] = time.time() - 301
        self.assertTrue(investor_refresh_due(now))
        self.assertFalse(investor_refresh_due(datetime(2026, 8, 18, 8, 0, tzinfo=KST)))
        self.assertFalse(investor_refresh_due(datetime(2026, 8, 18, 16, 0, tzinfo=KST)))


VIX_BASIC = {
    "closePrice": "18.13",
    "compareToPreviousClosePrice": "0.93",
    "fluctuationsRatio": "5.41",
    "openPriceRaw": "18.43",
    "highPriceRaw": "18.62",
    "lowPriceRaw": "18.03",
    "compareToPreviousPrice": {"code": "2", "name": "RISING"},
    "indexName": "VIX",
}

VIX_BARS = [
    {"localDate": "20260813", "closePrice": 16.2, "openPrice": 16.0, "highPrice": 16.5, "lowPrice": 15.8},
    {"localDate": "20260814", "closePrice": 17.1, "openPrice": 16.4, "highPrice": 17.4, "lowPrice": 16.1},
]

VKOSPI_LIVE = {
    "recentSecurity": {
        "change": "FALL",
        "changePrice": 1.20,
        "signedChangePrice": -1.20,
        "changePriceRate": 0.0237,
        "signedChangeRate": -0.0237,
        "tradePrice": 49.48,
        "openingPrice": 50.10,
        "highPrice": 50.80,
        "lowPrice": 49.20,
    }
}

VKOSPI_CANDLES = {
    "dayCandles": [
        {
            "date": "2026-08-14T00:00:00.000+00:00",
            "tradePrice": 55.31,
            "changePrice": 0.03,
            "changePriceRate": 0.000542,
            "change": "RISE",
        },
        {
            "date": "2026-08-13T00:00:00.000+00:00",
            "tradePrice": 55.28,
            "changePrice": -1.2,
            "changePriceRate": -0.02125,
            "change": "FALL",
        },
    ]
}

OIL_LIST = [
    {
        "reutersCode": "CLcv1",
        "name": "WTI",
        "closePrice": "83.98",
        "fluctuations": "0.77",
        "fluctuationsRatio": "0.93",
        "fluctuationsType": {"code": "2", "text": "상승", "name": "RISING"},
        "unit": "USD/BBL",
    },
    {
        "reutersCode": "LCOcv1",
        "name": "브렌트유",
        "closePrice": "92.57",
        "fluctuations": "0.59",
        "fluctuationsRatio": "0.64",
        "fluctuationsType": {"code": "2", "text": "상승", "name": "RISING"},
        "unit": "USD/BBL",
    },
    {
        "reutersCode": "DCBc1",
        "name": "두바이유",
        "closePrice": "91.38",
        "fluctuations": "-0.08",
        "fluctuationsRatio": "-0.09",
        "fluctuationsType": {"code": "5", "text": "하락", "name": "FALLING"},
        "unit": "USD/BBL",
    },
]

OIL_PRICES_WTI = [
    {
        "localTradedAt": "2026-08-14T16:00:00-05:00",
        "closePrice": "78.50",
        "fluctuations": "1.20",
        "fluctuationsRatio": "1.55",
        "fluctuationsType": {"code": "2", "text": "상승", "name": "RISING"},
        "openPrice": "77.10",
        "highPrice": "78.90",
        "lowPrice": "76.80",
    },
    {
        "localTradedAt": "2026-08-13T16:00:00-05:00",
        "closePrice": "77.30",
        "fluctuations": "-0.40",
        "fluctuationsRatio": "-0.51",
        "fluctuationsType": {"code": "5", "text": "하락", "name": "FALLING"},
        "openPrice": "77.80",
        "highPrice": "78.00",
        "lowPrice": "76.90",
    },
]

STANDARD_INTEREST_LIST = [
    {
        "nationType": "USA",
        "name": "미국연방준비은행",
        "closePrice": "4.00",
        "fluctuations": "0.00",
        "fluctuationsRatio": "-",
        "fluctuationsType": {"code": "3", "text": "보합", "name": "UNCHANGED"},
        "localTradedAt": "2026-10-29T03:00:00+09:00",
        "nextReleaseKoreaDate": "20261210",
    },
    {
        "nationType": "KOR",
        "name": "한국은행",
        "closePrice": "3.25",
        "fluctuations": "0.25",
        "fluctuationsRatio": "-",
        "fluctuationsType": {"code": "2", "text": "상승", "name": "RISING"},
        "localTradedAt": "2026-11-26T10:00:00+09:00",
        "nextReleaseKoreaDate": "20270114",
    },
]

EXCHANGE_LIST = {
    "majorList": [
        {
            "reutersCode": "FX_USDKRW",
            "name": "미국 USD",
            "closePrice": "1,320.00",
            "fluctuations": "-1.00",
            "fluctuationsRatio": "-0.08",
            "fluctuationsType": {"code": "5", "text": "하락", "name": "FALLING"},
            "unit": "KRW",
            "localTradedAt": "2026-12-05T21:57:39+09:00",
        },
        {
            "reutersCode": "FX_EURKRW",
            "name": "유럽 EUR",
            "closePrice": "1,429.23",
            "fluctuations": "0.90",
            "fluctuationsRatio": "0.06",
            "fluctuationsType": {"code": "2", "text": "상승", "name": "RISING"},
            "unit": "KRW",
            "localTradedAt": "2026-12-05T21:57:39+09:00",
        },
        {
            "reutersCode": "FX_JPYKRW",
            "name": "일본 JPY",
            "closePrice": "821.38",
            "fluctuations": "-0.11",
            "fluctuationsRatio": "-0.01",
            "fluctuationsType": {"code": "5", "text": "하락", "name": "FALLING"},
            "unit": "KRW",
            "localTradedAt": "2026-12-05T21:57:39+09:00",
        },
    ],
    "normalList": [],
}


class VixIndexTests(unittest.TestCase):
    def setUp(self):
        _CACHE["at"] = 0.0
        _CACHE["data"] = None
        _HIST_CACHE.clear()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._snap = os.path.join(self._tmpdir.name, "indices.json")
        self._path_patch = mock.patch.object(market_indices_mod, "INDEX_SNAPSHOT_PATH", self._snap)
        self._bg_patch = mock.patch.object(market_indices_mod, "_ALLOW_BACKGROUND", False)
        self._path_patch.start()
        self._bg_patch.start()

    def tearDown(self):
        self._bg_patch.stop()
        self._path_patch.stop()
        self._tmpdir.cleanup()

    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_vix_signs_a_drop(self, mock_get):
        falling = dict(VIX_BASIC)
        falling["compareToPreviousPrice"] = {"code": "5", "name": "FALLING"}
        falling["compareToPreviousClosePrice"] = "0.40"
        falling["fluctuationsRatio"] = "2.10"
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        resp.json = mock.Mock(return_value=falling)
        mock_get.return_value = resp
        row = _fetch_vix()
        self.assertEqual(row["key"], "vix")
        self.assertEqual(row["label"], "VIX")
        self.assertEqual(row["direction"], "down")
        self.assertAlmostEqual(row["change"], -0.40)
        self.assertAlmostEqual(row["change_pct"], -2.10)
        self.assertAlmostEqual(row["open"], 18.43)

    @mock.patch("utils.market_indices.Config.FRED_API_KEY", "test-fred-api-key")
    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_high_yield_spread_uses_latest_nonmissing_observations(self, mock_get):
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        resp.json = mock.Mock(return_value={
            "observations": [
                {"date": "2026-08-13", "value": "3.21"},
                {"date": "2026-08-14", "value": "."},
                {"date": "2026-08-17", "value": "3.28"},
            ]
        })
        mock_get.return_value = resp

        row = _fetch_high_yield_spread()

        self.assertEqual(mock_get.call_args.args[0], market_indices_mod.FRED_OBSERVATIONS_URL)
        self.assertEqual(mock_get.call_args.kwargs["params"]["api_key"], "test-fred-api-key")
        self.assertEqual(mock_get.call_args.kwargs["params"]["series_id"], "BAMLH0A0HYM2")
        self.assertEqual(row["key"], "hy-oas")
        self.assertEqual(row["label"], "하이일드 스프레드")
        self.assertAlmostEqual(row["value"], 3.28)
        self.assertAlmostEqual(row["change"], 0.07)
        self.assertEqual(row["direction"], "up")
        self.assertEqual(row["unit"], "%")
        self.assertEqual(row["as_of"], "2026-08-17")

    def test_fetch_high_yield_spread_requires_api_key(self):
        with mock.patch("utils.market_indices.Config.FRED_API_KEY", ""):
            with self.assertRaisesRegex(RuntimeError, "FRED_API_KEY is not configured"):
                _fetch_high_yield_spread()

    @mock.patch("utils.market_indices.Config.FRED_API_KEY", "test-fred-api-key")
    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_high_yield_spread_reports_http_status_without_key(self, mock_get):
        response = mock.Mock()
        http_error = market_indices_mod.requests.exceptions.HTTPError()
        http_error.response = mock.Mock(status_code=400)
        response.raise_for_status.side_effect = http_error
        mock_get.return_value = response

        with self.assertRaisesRegex(RuntimeError, "FRED API returned HTTP 400") as caught:
            _fetch_high_yield_spread()
        self.assertNotIn("test-fred-api-key", str(caught.exception))

    @mock.patch("utils.market_indices.Config.FRED_API_KEY", "test-fred-api-key")
    @mock.patch(
        "utils.market_indices.requests.get",
        side_effect=market_indices_mod.requests.exceptions.ReadTimeout("secret query"),
    )
    def test_fetch_high_yield_spread_does_not_expose_api_key_in_errors(self, _mock_get):
        with self.assertRaisesRegex(RuntimeError, "FRED API request failed \\(ReadTimeout\\)") as caught:
            _fetch_high_yield_spread()
        self.assertNotIn("test-fred-api-key", str(caught.exception))

    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_vkospi_signs_a_drop(self, mock_get):
        payload = {
            "recentSecurity": {
                "change": "FALL",
                "changePrice": 1.20,
                "changePriceRate": 0.0237,
                "tradePrice": 49.48,
                "openingPrice": 50.10,
                "highPrice": 50.80,
                "lowPrice": 49.20,
            }
        }
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        resp.json = mock.Mock(return_value=payload)
        mock_get.return_value = resp
        row = _fetch_vkospi()
        self.assertEqual(row["key"], "vkospi")
        self.assertEqual(row["label"], "VKOSPI")
        self.assertEqual(row["direction"], "down")
        self.assertAlmostEqual(row["value"], 49.48)
        self.assertAlmostEqual(row["change"], -1.20)
        self.assertAlmostEqual(row["change_pct"], -2.37)
        self.assertAlmostEqual(row["open"], 50.10)

    @mock.patch("utils.market_indices.kst_today")
    @mock.patch("utils.market_indices.requests.get")
    @mock.patch("utils.market_indices.Config.FRED_API_KEY", "test-fred-api-key")
    def test_live_orders_vix_before_kospi(self, mock_get, mock_today):
        mock_today.return_value = datetime(2026, 8, 18).date()

        def _resp(url, **kwargs):
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            if ".VIX" in url:
                r.json = mock.Mock(return_value=VIX_BASIC)
            elif "api.stlouisfed.org/fred/series/observations" in url:
                r.json = mock.Mock(return_value={
                    "observations": [{"date": "2026-08-17", "value": "3.28"}]
                })
            elif "O2901P" in url:
                r.json = mock.Mock(return_value=VKOSPI_LIVE)
            elif ".IXIC" in url:
                r.json = mock.Mock(return_value={
                    "closePrice": "25,437.00",
                    "compareToPreviousClosePrice": "747.73",
                    "fluctuationsRatio": "2.86",
                    "openPriceRaw": "25592.49",
                    "highPriceRaw": "25673.00",
                    "lowPriceRaw": "25177.33",
                    "compareToPreviousPrice": {"code": "5", "name": "FALLING"},
                })
            elif ".DJI" in url:
                r.json = mock.Mock(return_value={
                    "closePrice": "51,770.31",
                    "compareToPreviousClosePrice": "-572.25",
                    "fluctuationsRatio": "-1.09",
                    "compareToPreviousPrice": {"code": "5", "name": "FALLING"},
                })
            elif "query1.finance.yahoo.com" in url:
                r.json = mock.Mock(return_value={"chart": {"result": [{
                    "meta": {
                        "regularMarketPrice": 5000,
                        "previousClose": 4990,
                        "regularMarketDayOpen": 4995,
                        "regularMarketDayHigh": 5010,
                        "regularMarketDayLow": 4980,
                    }
                }]}})
            elif "api/realtime" in url:
                code = url.rsplit(":", 1)[-1]
                r.json = mock.Mock(return_value=_poll_payload(code))
            elif "marketindex/energy" in url:
                r.json = mock.Mock(return_value=OIL_LIST)
            elif "marketindex/standardInterest" in url:
                r.json = mock.Mock(return_value=STANDARD_INTEREST_LIST)
            elif "marketindex/exchange" in url:
                r.json = mock.Mock(return_value=EXCHANGE_LIST)
            else:
                r.text = ""
            return r

        mock_get.side_effect = _resp
        payload = fetch_market_indices(force=True)
        keys = [row["key"] for row in payload["indices"]]
        self.assertEqual(
            keys,
            [
                "vix", "hy-oas", "vkospi", "kospi", "kosdaq", "fut", "nasdaq", "dow",
                "sp500-fut", "nasdaq-fut", "dow-fut", "wti", "brent", "dubai",
                "bok-rate", "fed-rate", "usd-krw", "eur-krw", "jpy-krw",
            ],
        )
        vix = next(row for row in payload["indices"] if row["key"] == "vix")
        self.assertAlmostEqual(vix["value"], 18.13)
        self.assertEqual(vix["direction"], "up")
        self.assertAlmostEqual(vix["change_pct"], 5.41)
        vkospi = next(row for row in payload["indices"] if row["key"] == "vkospi")
        self.assertEqual(vkospi["label"], "VKOSPI")
        self.assertAlmostEqual(vkospi["value"], 49.48)
        self.assertEqual(vkospi["direction"], "down")
        self.assertAlmostEqual(vkospi["change"], -1.20)
        self.assertAlmostEqual(vkospi["change_pct"], -2.37)
        future = next(row for row in payload["indices"] if row["key"] == "fut")
        self.assertEqual(future["label"], "코스피200 야간선물")
        self.assertAlmostEqual(future["value"], 6977.94)
        self.assertAlmostEqual(future["change"], 25.0)
        self.assertTrue(any("SERVICE_INDEX:FUT" in call.args[0] for call in mock_get.call_args_list))
        nasdaq = next(row for row in payload["indices"] if row["key"] == "nasdaq")
        self.assertEqual(nasdaq["label"], "나스닥")
        self.assertAlmostEqual(nasdaq["value"], 25437.0)
        self.assertAlmostEqual(nasdaq["change"], -747.73)
        self.assertAlmostEqual(nasdaq["change_pct"], -2.86)
        dow = next(row for row in payload["indices"] if row["key"] == "dow")
        self.assertEqual(dow["label"], "다우")
        self.assertAlmostEqual(dow["value"], 51770.31)
        self.assertAlmostEqual(dow["change"], -572.25)
        sp500_future = next(row for row in payload["indices"] if row["key"] == "sp500-fut")
        self.assertEqual(sp500_future["label"], "S&P500 선물")
        self.assertAlmostEqual(sp500_future["value"], 5000)
        self.assertAlmostEqual(sp500_future["change"], 10)
        self.assertAlmostEqual(sp500_future["change_pct"], 0.2)
        wti = next(row for row in payload["indices"] if row["key"] == "wti")
        self.assertEqual(wti["label"], "WTI")
        self.assertAlmostEqual(wti["value"], 83.98)
        self.assertEqual(wti["direction"], "up")
        self.assertAlmostEqual(wti["change"], 0.77)
        self.assertAlmostEqual(wti["change_pct"], 0.93)
        brent = next(row for row in payload["indices"] if row["key"] == "brent")
        self.assertEqual(brent["label"], "브렌트유")
        self.assertAlmostEqual(brent["value"], 92.57)
        dubai = next(row for row in payload["indices"] if row["key"] == "dubai")
        self.assertEqual(dubai["label"], "두바이유")
        self.assertEqual(dubai["direction"], "down")
        self.assertAlmostEqual(dubai["change"], -0.08)
        self.assertAlmostEqual(dubai["change_pct"], -0.09)
        bok = next(row for row in payload["indices"] if row["key"] == "bok-rate")
        self.assertEqual(bok["label"], "한은")
        self.assertAlmostEqual(bok["value"], 3.25)
        self.assertEqual(bok["direction"], "up")
        self.assertAlmostEqual(bok["change"], 0.25)
        self.assertEqual(bok["unit"], "%")
        self.assertEqual(bok["next_release"], "2027-01-14")
        fed = next(row for row in payload["indices"] if row["key"] == "fed-rate")
        self.assertEqual(fed["label"], "연준")
        self.assertAlmostEqual(fed["value"], 4.0)
        self.assertEqual(fed["direction"], "flat")
        usd = next(row for row in payload["indices"] if row["key"] == "usd-krw")
        self.assertEqual(usd["label"], "달러")
        self.assertAlmostEqual(usd["value"], 1320.0)
        self.assertEqual(usd["direction"], "down")
        self.assertAlmostEqual(usd["change"], -1.0)
        self.assertAlmostEqual(usd["change_pct"], -0.08)

    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_us_future_uses_chart_previous_close_fallback(self, mock_get):
        response = mock.Mock()
        response.raise_for_status = mock.Mock()
        response.json = mock.Mock(return_value={"chart": {"result": [{
            "meta": {
                "regularMarketPrice": 19950.5,
                "chartPreviousClose": 20000,
                "regularMarketDayHigh": 20100,
            }
        }]}})
        mock_get.return_value = response

        row = market_indices_mod._fetch_us_future("NQ=F", "nasdaq-fut", "나스닥 선물")

        self.assertEqual(row["direction"], "down")
        self.assertAlmostEqual(row["change"], -49.5)
        self.assertAlmostEqual(row["change_pct"], -0.25)
        self.assertAlmostEqual(row["high"], 20100)

    @mock.patch("utils.market_indices.kst_today")
    @mock.patch("utils.market_indices.requests.get")
    def test_historical_vix_uses_prior_close(self, mock_get, mock_today):
        mock_today.return_value = mock.Mock(isoformat=lambda: "2026-08-15")

        def _resp(url, **kwargs):
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            if ".VIX" in url:
                r.json = mock.Mock(return_value=VIX_BARS)
            elif "day_candles" in url:
                r.json = mock.Mock(return_value=VKOSPI_CANDLES)
            elif "siseJson" in url:
                r.text = KR_JSON if "KOSPI" in url else KOSDAQ_JSON
            else:
                r.json = mock.Mock(return_value=[])
            return r

        mock_get.side_effect = _resp
        payload = fetch_market_indices_for_date("2026-08-14")
        vix = next(row for row in payload["indices"] if row["key"] == "vix")
        self.assertFalse(vix["closed"])
        self.assertAlmostEqual(vix["value"], 17.1)
        self.assertAlmostEqual(vix["change"], round(17.1 - 16.2, 2))
        self.assertEqual(payload["indices"][0]["key"], "vix")
        vkospi = next(row for row in payload["indices"] if row["key"] == "vkospi")
        self.assertFalse(vkospi["closed"])
        self.assertAlmostEqual(vkospi["value"], 55.31)
        self.assertAlmostEqual(vkospi["change"], 0.03)
        self.assertAlmostEqual(vkospi["change_pct"], 0.05)
        self.assertIsNone(vkospi["open"])
        self.assertEqual(payload["indices"][1]["key"], "vkospi")
        self.assertEqual(payload["indices"][2]["key"], "kospi")
        candle_calls = [c for c in mock_get.call_args_list if "day_candles" in c.args[0]]
        self.assertEqual(candle_calls[0].kwargs["params"]["to"], "2026-08-15")

    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_oils_from_energy_list(self, mock_get):
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        resp.json = mock.Mock(return_value=OIL_LIST)
        mock_get.return_value = resp
        rows = _fetch_oils()
        self.assertEqual([r["key"] for r in rows], ["wti", "brent", "dubai"])
        self.assertAlmostEqual(rows[0]["value"], 83.98)
        self.assertEqual(rows[2]["direction"], "down")
        self.assertAlmostEqual(rows[2]["change"], -0.08)

    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_central_bank_rates(self, mock_get):
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        resp.json = mock.Mock(return_value=STANDARD_INTEREST_LIST)
        mock_get.return_value = resp
        rows = _fetch_central_bank_rates()
        self.assertEqual([r["key"] for r in rows], ["bok-rate", "fed-rate"])
        self.assertAlmostEqual(rows[0]["value"], 3.25)
        self.assertAlmostEqual(rows[0]["change"], 0.25)
        self.assertIsNone(rows[0].get("change_pct"))
        self.assertEqual(rows[0]["as_of"], "2026-11-26")
        self.assertEqual(rows[1]["direction"], "flat")
        self.assertEqual(rows[1]["next_release"], "2026-12-10")

    @mock.patch("utils.market_indices.requests.get")
    def test_fetch_exchange_rates(self, mock_get):
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        resp.json = mock.Mock(return_value=EXCHANGE_LIST)
        mock_get.return_value = resp
        rows = _fetch_exchange_rates()
        self.assertEqual([r["key"] for r in rows], ["usd-krw", "eur-krw", "jpy-krw"])
        self.assertAlmostEqual(rows[0]["value"], 1320.0)
        self.assertEqual(rows[0]["direction"], "down")
        self.assertAlmostEqual(rows[1]["value"], 1429.23)
        self.assertEqual(rows[1]["direction"], "up")
        self.assertEqual(rows[2]["unit"], "KRW")

    @mock.patch("utils.market_indices.requests.get")
    def test_oil_index_on_date(self, mock_get):
        resp = mock.Mock()
        resp.raise_for_status = mock.Mock()
        resp.json = mock.Mock(return_value=OIL_PRICES_WTI)
        mock_get.return_value = resp
        row = _oil_index_on_date("CLcv1", "wti", "WTI", "2026-08-14")
        self.assertFalse(row["closed"])
        self.assertAlmostEqual(row["value"], 78.50)
        self.assertAlmostEqual(row["change"], 1.20)
        self.assertAlmostEqual(row["change_pct"], 1.55)
        self.assertAlmostEqual(row["open"], 77.10)
        self.assertEqual(row["session_date"], "2026-08-14")


class IndexCacheServeTests(unittest.TestCase):
    def setUp(self):
        _CACHE["at"] = 0.0
        _CACHE["data"] = None
        _YEAR_CACHE["at"] = 0.0
        _YEAR_CACHE["series"] = None
        _YEAR_CACHE["ok"] = False
        self._tmpdir = tempfile.TemporaryDirectory()
        self._snap = os.path.join(self._tmpdir.name, "indices.json")
        self._path_patch = mock.patch.object(market_indices_mod, "INDEX_SNAPSHOT_PATH", self._snap)
        self._bg_patch = mock.patch.object(market_indices_mod, "_ALLOW_BACKGROUND", False)
        self._path_patch.start()
        self._bg_patch.start()

    def tearDown(self):
        self._bg_patch.stop()
        self._path_patch.stop()
        self._tmpdir.cleanup()

    @mock.patch("utils.market_indices.requests.get")
    def test_memory_cache_skips_http(self, mock_get):
        _CACHE["at"] = time.time()
        _CACHE["data"] = {
            "updated_at": "2026-08-18T10:00:00",
            "date": "2026-08-18",
            "as_of": "live",
            "indices": [{"key": "kospi", "label": "코스피", "value": 7000.0}],
            "errors": [],
        }
        payload = fetch_market_indices(force=False)
        mock_get.assert_not_called()
        self.assertEqual(payload["indices"][0]["key"], "kospi")
        self.assertIn(payload.get("as_of"), ("live", "cache"))

    @mock.patch("utils.market_indices._fetch_year_closes_map")
    @mock.patch("utils.market_indices.requests.get")
    def test_force_refresh_does_not_block_on_year(self, mock_get, mock_year):
        mock_year.side_effect = AssertionError("year closes must not run inline")

        def _resp(url, **kwargs):
            r = mock.Mock()
            r.raise_for_status = mock.Mock()
            if ".VIX" in url:
                r.json = mock.Mock(return_value=VIX_BASIC)
            elif "O2901P" in url:
                r.json = mock.Mock(return_value=VKOSPI_LIVE)
            elif "marketindex/energy" in url:
                r.json = mock.Mock(return_value=OIL_LIST)
            elif "marketindex/standardInterest" in url:
                r.json = mock.Mock(return_value=STANDARD_INTEREST_LIST)
            elif "marketindex/exchange" in url:
                r.json = mock.Mock(return_value=EXCHANGE_LIST)
            elif ".IXIC" in url or ".DJI" in url:
                r.json = mock.Mock(return_value={
                    "closePrice": "1",
                    "compareToPreviousClosePrice": "0",
                    "fluctuationsRatio": "0",
                    "compareToPreviousPrice": {"code": "3", "name": "UNCHANGED"},
                })
            elif "api/realtime" in url:
                code = url.rsplit(":", 1)[-1]
                r.json = mock.Mock(return_value=_poll_payload(code))
            elif "query1.finance.yahoo.com" in url:
                r.json = mock.Mock(return_value={"chart": {"result": [{
                    "meta": {
                        "regularMarketPrice": 5000,
                        "previousClose": 4990,
                    }
                }]}})
            else:
                r.text = ""
            return r

        mock_get.side_effect = _resp
        with mock.patch("utils.market_indices.kst_today") as mock_today:
            mock_today.return_value = mock.Mock(isoformat=lambda: "2026-08-18")
            payload = fetch_market_indices(force=True)
        self.assertTrue(payload["indices"])
        mock_year.assert_not_called()
        self.assertTrue(os.path.exists(self._snap))


class YearChartTests(unittest.TestCase):
    def setUp(self):
        _YEAR_CACHE["at"] = 0.0
        _YEAR_CACHE["series"] = None
        _YEAR_CACHE["ok"] = False

    def test_closes_from_chart_rows_sorted(self):
        rows = [
            {"localDate": "20261030", "closePrice": "3.5"},
            {"localDate": "bad", "closePrice": 9},
            {"localDate": "20251027", "closePrice": 1},
            {"localDate": "20260102", "closePrice": 2.2},
        ]
        self.assertEqual(_closes_from_chart_rows(rows), [1.0, 2.2, 3.5])
        self.assertEqual(_closes_from_chart_rows({"nope": True}), [])

    def test_downsample_keeps_ends(self):
        closes = [float(i) for i in range(200)]
        out = _downsample_closes(closes, 10)
        self.assertEqual(out[0], 0.0)
        self.assertEqual(out[-1], 199.0)
        self.assertLessEqual(len(out), 10)
        self.assertEqual(_downsample_closes([1.0, 2.0], 10), [1.0, 2.0])

    def test_live_tail_skips_tiny_move(self):
        self.assertEqual(_with_live_tail([100.0, 110.0], 110.01), [100.0, 110.0])
        self.assertEqual(_with_live_tail([100.0, 110.0], 112.0), [100.0, 110.0, 112.0])

    @mock.patch("utils.market_indices._fetch_year_closes_map")
    def test_year_cache_and_attach(self, mock_fetch):
        mock_fetch.return_value = {
            "kospi": [
                {"date": "2025-01-02", "close": 100.0},
                {"date": "2025-06-02", "close": 120.0},
            ],
            "dow": [
                {"date": "2025-01-02", "close": 30000.0},
                {"date": "2025-06-02", "close": 31000.0},
            ],
        }
        first = _cached_year_closes()
        again = _cached_year_closes()
        self.assertEqual(first["kospi"][0]["close"], 100.0)
        mock_fetch.assert_called_once()
        self.assertIs(again, first)
        with mock.patch("utils.market_indices.kst_today") as mock_today:
            mock_today.return_value = mock.Mock(isoformat=lambda: "2025-12-01")
            out = _with_year_closes({
                "indices": [
                    {"key": "kospi", "value": 130.0},
                    {"key": "vix", "value": 18.0},
                    {"key": "dow", "value": 31000.0},
                ]
            })
        self.assertEqual(out["indices"][0]["year_closes"], [100.0, 120.0, 130.0])
        self.assertEqual(
            out["indices"][0]["year_points"][-1],
            {"date": "2025-12-01", "close": 130.0},
        )
        self.assertNotIn("year_closes", out["indices"][1])
        self.assertEqual(out["indices"][2]["year_closes"], [30000.0, 31000.0])

    @mock.patch("utils.market_indices._fetch_year_closes_map")
    def test_fetch_index_year_points_filters_keys(self, mock_fetch):
        mock_fetch.return_value = {
            "kospi": [
                {"date": "2025-01-02", "close": 100.0},
                {"date": "2025-06-02", "close": 120.0},
            ],
            "nasdaq": [
                {"date": "2025-01-02", "close": 20000.0},
                {"date": "2025-06-02", "close": 21000.0},
            ],
        }
        out = fetch_index_year_points(["kospi", "kosdaq"])
        self.assertIn("kospi", out)
        self.assertNotIn("nasdaq", out)
        self.assertEqual(out["kospi"][-1]["close"], 120.0)


if __name__ == "__main__":
    unittest.main()
