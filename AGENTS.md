# Stocke agent guide

키움증권 자동매매·분석 서버다. 코드를 바꾸기 전에 이 파일과 관련 `docs/PRD_*.md`를 확인한다.

## 안전

- `.env`, 키움 앱키·시크릿·계좌번호·비밀번호를 읽어서 출력하거나 커밋하지 않는다.
- 기본 계좌 모드는 mock이다 (`KIWOOM_USE_MOCK_ACCOUNT`, `core/config.py`의 `get_account_mode()`). 실계좌 주문, 토큰 재발급, 운영 DB 변경은 사용자가 명시한 경우에만 한다.
- `tests/api/`, `tests/buy_order/`, `tests/signal/`, `tests/stop_loss/` 아래 일부 `test_*.py`는 pytest가 아니라 실 API·실 DB 수동 스크립트다. `tests/conftest.py`의 `collect_ignore`를 유지하고, `--execute` 류 옵션으로 실제 주문을 내지 않는다.
- 자동 테스트는 시세·주문·텔레그램을 mock/monkeypatch 한다. 운영 `logs/_rsi_ladder_state.json`이나 `stock_pipeline.db`를 테스트가 건드리지 않게 한다.

## 실행

Windows, 저장소 루트 기준.

```bat
.\venv\Scripts\python.exe -m pytest tests/test_ladder_collapse.py -q
.\venv\Scripts\python.exe -m pytest tests -q
.\server.bat start
.\server.bat stop
.\server.bat restart
.\server.bat status
```

- 대시보드: http://127.0.0.1:8000/dashboard
- 매수사다리: http://127.0.0.1:8000/ladder
- 분석: http://127.0.0.1:8000/analysis
- 로그: `logs/server.log`, `logs/access.log`
- 서버가 이미 떠 있으면 재시작은 `.\server.bat restart`만 사용한다.

## 구조

| 역할 | 경로 |
|------|------|
| FastAPI 앱 | `core/main.py` |
| 설정·계좌 모드 | `core/config.py` |
| HTTP 라우터 | `core/routers/` |
| 자동매매·손절·사다리 스케줄러 | `managers/` |
| 전략·사다리 판정 | `utils/` |
| 키움 API | `api/` |
| 화면 | `static/` |
| 기획 | `docs/PRD_*.md` |
| 자동 테스트 | `tests/test_*.py` |

매수사다리 핵심:

- 판정: `utils/rsi_ladder.py`, `utils/ladder_collapse.py`, `utils/ladder_confirmation.py`
- 감시·주문: `managers/rsi_ladder_scheduler.py`
- 화면: `static/ladder.html`, `static/ladder.js`
- 상태 파일: `logs/_rsi_ladder_state.json`

추세 붕괴는 확정 일봉 기준 신호 2개 이상이면 자동 추가매수만 보류하고, 매도 감시는 유지한다. 붕괴 규칙을 바꾸면 `tests/test_ladder_collapse.py`와 화면 표시를 같이 맞춘다.

## 작업 방식

- 요청 범위의 파일만 수정한다. 관련 없는 리팩토링·포맷 변경은 하지 않는다.
- 전략·주문·스케줄러를 바꾸면 대응 `tests/test_*.py`를 추가하거나 고친 뒤 pytest로 확인한다.
- UI, 라우팅, 화면 데이터를 바꾸면 해당 페이지를 브라우저에서 실제 조작해 확인한다.
- 사용자에게 한국어로 답한다. 커밋은 사용자가 요청할 때만 한다.
