@echo off
REM 매년 1월 1일 KRX 평일 휴장일 저장 (작업 스케줄러용)
cd /d "%~dp0"
if exist "venv\Scripts\python.exe" (
  "venv\Scripts\python.exe" "scripts\krx_holiday_batch.py" %*
) else if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" "scripts\krx_holiday_batch.py" %*
) else (
  python "scripts\krx_holiday_batch.py" %*
)
exit /b %ERRORLEVEL%
