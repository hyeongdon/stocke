"""대시보드 첫 로드 최적화 — 숨은 탭 API 지연, 중복 요청 공유, gzip, Chart.js defer."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_JS = (ROOT / "static" / "dashboard.js").read_text(encoding="utf-8")
DASHBOARD_HTML = (ROOT / "static" / "dashboard.html").read_text(encoding="utf-8")
MAIN_PY = (ROOT / "core" / "main.py").read_text(encoding="utf-8")


def _function_body(src: str, name: str) -> str:
    needle = f"function {name}("
    start = src.find(needle)
    assert start >= 0, f"{name} 함수가 없습니다"
    paren = src.find(")", start)
    brace = src.find("{", paren)
    depth = 0
    for idx in range(brace, len(src)):
        if src[idx] == "{":
            depth += 1
        elif src[idx] == "}":
            depth -= 1
            if depth == 0:
                return src[brace : idx + 1]
    raise AssertionError(f"{name} 함수 본문을 찾지 못했습니다")


def test_refresh_all_loads_first_screen_only():
    body = _function_body(DASHBOARD_JS, "refreshAll")
    assert "loadMarketIndices()" in body
    assert "loadAccount(" in body
    assert "loadPositions(" in body
    assert "loadActivity()" in body
    assert "loadLog()" in body
    assert "loadVisibleTabData(" in body
    assert "loadThemeBatchStatus()" not in body
    assert "loadTelegram()" not in body
    assert "loadPerformance(" not in body
    assert "loadSells()" not in body
    assert "loadOrders()" not in body
    assert "loadSettings()" not in body
    assert "loadRwm()" not in body
    assert "loadOverseasAccount()" not in body


def test_hidden_tab_data_loads_when_visible():
    body = _function_body(DASHBOARD_JS, "loadVisibleTabData")
    assert "loadPerformance(" in body
    assert "loadOverseasAccount()" in body
    assert "loadThemeBatchStatus()" in body
    assert "loadTelegram()" in body
    assert "loadActiveCandidate()" in body


def test_shared_fetches_dedupe_balance_orders_and_activity():
    assert "function sharedFetchJSON(" in DASHBOARD_JS
    assert "fetchAccountBalance(" in DASHBOARD_JS
    assert "fetchTradingOrders(" in DASHBOARD_JS
    assert "fetchSellOrdersAll(" in DASHBOARD_JS
    assert "fetchActivityLog(" in DASHBOARD_JS
    widget = _function_body(DASHBOARD_JS, "loadMobileWidget")
    assert "/account/balance" not in widget
    assert "/positions/" not in widget
    assert "activity-log?limit=20" not in widget
    log_body = _function_body(DASHBOARD_JS, "loadLog")
    orders_body = _function_body(DASHBOARD_JS, "loadOrders")
    assert "fetchSellOrdersAll()" in log_body
    assert "fetchTradingOrders()" in log_body
    assert "fetchSellOrdersAll()" in orders_body
    assert "fetchTradingOrders()" in orders_body


def test_positions_wait_for_shared_balance_instead_of_second_account_load():
    body = _function_body(DASHBOARD_JS, "loadPositions")
    assert "fetchAccountBalance()" in body
    assert "await loadAccount()" not in body


def test_chart_js_is_deferred_and_gzip_enabled():
    assert 'chart.umd.min.js"></script>' not in DASHBOARD_HTML.split("</head>", 1)[0]
    assert 'defer src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"' in DASHBOARD_HTML
    assert 'defer src="/static/dashboard.js?v=219"' in DASHBOARD_HTML
    assert "GZipMiddleware" in MAIN_PY
