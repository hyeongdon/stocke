@echo off
REM 차트 OHLCV 마트 — 평일 장후 일봉만 (fundamental)
REM 작업 스케줄러: Stocke-ChartOhlcvBatch

cd /d "%~dp0"

if not exist "logs" mkdir "logs"

REM --deep-budget 0 = 얕은 종목 전부 깊게(연속조회). 이미 충분한 종목은 최신 1페이지만.
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" "scripts\chart_ohlcv_mart_batch.py" --scope fundamental --intervals 1D --deep-budget 0 --workers 1 --sleep 0.3 %*
) else if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" "scripts\chart_ohlcv_mart_batch.py" --scope fundamental --intervals 1D --deep-budget 0 --workers 1 --sleep 0.3 %*
) else (
    python "scripts\chart_ohlcv_mart_batch.py" --scope fundamental --intervals 1D --deep-budget 0 --workers 1 --sleep 0.3 %*
)

exit /b %ERRORLEVEL%
