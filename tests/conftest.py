"""pytest 수집 설정.

아래 파일은 실제 키움 API·운영 DB에 붙는 수동 점검 스크립트다(`python tests/api/test_token.py` 등으로 직접 실행).
pytest 수집 시 운영 토큰 재발급·DB 변경 위험이 있고, 모듈 import 시 sys.stdout 을 교체해 캡처가 깨지므로 제외한다.
"""

import pytest


@pytest.fixture(autouse=True)
def _isolate_ladder_cash_reserve(monkeypatch):
    """운영 사다리 상태 파일의 예약 현금이 다른 매수 검증 테스트를 흔들지 않게 한다."""
    monkeypatch.setattr("utils.ladder_cash.load_reserved_add_cash", lambda **kw: 0)


collect_ignore = [
    "api/test_account_balance.py",
    "api/test_naver_crawler.py",
    "api/test_token.py",
    "api/test_watchlist_sync.py",
    "buy_order/test_buy_order.py",
    "buy_order/test_buy_executor_debug.py",
    "signal/test_condition_monitor.py",
    "signal/test_signal_manager.py",
    "stop_loss/test_stop_loss.py",
    "stop_loss/test_stop_loss_debug.py",
]
