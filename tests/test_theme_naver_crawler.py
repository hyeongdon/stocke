"""네이버 테마 크롤러 — JSON 본경로, 데모 fallback 없음."""
from utils import theme_naver_crawler as crawler


class _Resp:
    def __init__(self, payload=None, text="", status_code=200, encoding="utf-8"):
        self._payload = payload
        self.text = text
        self.status_code = status_code
        self.encoding = encoding

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def json(self):
        return self._payload


def test_mobile_list_paginates_and_limit_zero_returns_all(monkeypatch):
    pages = {
        1: {
            "totalCount": 3,
            "groups": [
                {"no": 10, "name": "원전", "changeRate": 1.2},
                {"no": 11, "name": "HBM"},
            ],
        },
        2: {
            "totalCount": 3,
            "groups": [{"no": 12, "name": "2차전지"}],
        },
    }

    def fake_get(url, params=None, headers=None, timeout=15):
        assert "m.stock.naver.com/api/stocks/theme" in url
        page = int((params or {}).get("page") or 1)
        return _Resp(pages.get(page, {"totalCount": 3, "groups": []}))

    monkeypatch.setattr(crawler.requests, "get", fake_get)
    themes = crawler.crawl_theme_list(limit=0)
    assert [t["theme_no"] for t in themes] == ["10", "11", "12"]
    assert crawler.crawl_theme_list(limit=2)[1]["theme_name"] == "HBM"


def test_empty_mobile_and_html_returns_no_demo(monkeypatch):
    def fake_get(url, params=None, headers=None, timeout=15):
        if "m.stock.naver.com" in url:
            return _Resp({"totalCount": 0, "groups": []})
        return _Resp(text="<html><body>no themes</body></html>")

    monkeypatch.setattr(crawler.requests, "get", fake_get)
    assert crawler.crawl_theme_list(limit=0) == []
    assert crawler.crawl_theme_list(limit=20) == []


def test_detail_parses_item_code_and_name(monkeypatch):
    def fake_get(url, params=None, headers=None, timeout=15):
        return _Resp(
            {
                "totalCount": 2,
                "themeDescription": "원전 테마",
                "groupInfo": {"changeRate": 3.1},
                "stocks": [
                    {"itemCode": "005930", "stockName": "삼성전자"},
                    {"itemCode": "000660", "stockName": "SK하이닉스"},
                ],
            }
        )

    monkeypatch.setattr(crawler.requests, "get", fake_get)
    monkeypatch.setattr(crawler.time, "sleep", lambda *_a, **_k: None)
    detail = crawler.crawl_theme_detail("15")
    assert [s["stock_code"] for s in detail["stocks"]] == ["005930", "000660"]
    assert detail["theme_description"] == "원전 테마"
    assert crawler.crawl_theme_stocks("15")[0]["stock_name"] == "삼성전자"


def test_demo_theme_no_helper():
    assert crawler.is_demo_theme_no("fb_ai")
    assert not crawler.is_demo_theme_no("15")
    assert crawler.MIN_FULL_THEME_COUNT == 200
