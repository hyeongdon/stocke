from unittest.mock import patch

from utils.public_urls import (
    analysis_chart_go_url,
    analysis_chart_path,
    analysis_chart_reply_markup,
    analysis_chart_url,
    normalize_public_stock_code,
    public_site_origin,
)


def test_normalize_public_stock_code():
    assert normalize_public_stock_code("A005930") == "005930"
    assert normalize_public_stock_code("5930") == "005930"
    assert normalize_public_stock_code("0010F0") == ""
    assert analysis_chart_url("0010F0") is None


def test_analysis_chart_path():
    assert analysis_chart_path("005930") == "/analysis?view=chart&code=005930"
    assert analysis_chart_path("A001720") == "/analysis?view=chart&code=001720"


def test_analysis_chart_url_uses_account_site_origin():
    with patch("utils.public_urls.get_account_mode", return_value="mock"), patch(
        "utils.public_urls.Config.MOCK_SITE_URL",
        "https://hyungdon.store/login?next=/dashboard",
    ):
        assert public_site_origin() == "https://hyungdon.store"
        assert (
            analysis_chart_url("005930")
            == "https://hyungdon.store/analysis?view=chart&code=005930"
        )
        assert (
            analysis_chart_go_url("005930")
            == "https://hyungdon.store/go/chart?code=005930"
        )
        markup = analysis_chart_reply_markup("005930")
        assert markup == {
            "inline_keyboard": [[
                {
                    "text": "📊 바로가기",
                    "url": "https://hyungdon.store/go/chart?code=005930",
                }
            ]]
        }


def test_analysis_chart_url_real_site():
    with patch("utils.public_urls.get_account_mode", return_value="real"), patch(
        "utils.public_urls.Config.REAL_SITE_URL",
        "http://144.24.81.83:8001/dashboard",
    ):
        assert (
            analysis_chart_url("001720")
            == "http://144.24.81.83:8001/analysis?view=chart&code=001720"
        )
