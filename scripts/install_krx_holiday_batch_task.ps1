# Windows 작업 스케줄러 — 매년 1월 1일 KRX 평일 휴장일 저장
# 사용:
#   powershell -ExecutionPolicy Bypass -File scripts\install_krx_holiday_batch_task.ps1
#   powershell ... -At "00:20"
#   powershell ... -Uninstall

param(
    [string]$TaskName = "stocke-krx-holiday-batch",
    [string]$At = "00:20",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$batPath = Join-Path $projectRoot "run_krx_holiday_batch.bat"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    schtasks.exe /Delete /TN $TaskName /F 2>$null | Out-Null
    Write-Host "작업 제거 완료: $TaskName" -ForegroundColor Green
    exit 0
}

if (!(Test-Path $batPath)) {
    throw "배치 런처를 찾을 수 없습니다: $batPath"
}

try {
    $null = [DateTime]::ParseExact($At, "HH:mm", $null)
} catch {
    throw "시간 형식 오류. 예: -At `"00:20`""
}

# New-ScheduledTaskTrigger -Monthly 는 일부 Windows에서 미지원 → schtasks MONTHLY 사용
$tr = "`"$batPath`""
$create = & schtasks.exe /Create /TN $TaskName /TR $tr /SC MONTHLY /M JAN /D 1 /ST $At /RL LIMITED /F 2>&1
if ($LASTEXITCODE -ne 0) {
    throw "schtasks 등록 실패 (exit=$LASTEXITCODE): $create"
}

try {
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
    Set-ScheduledTask -TaskName $TaskName -Settings $settings | Out-Null
} catch {
    Write-Host "경고: 작업 설정 보강 실패 (등록은 완료됨): $($_.Exception.Message)" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "등록 완료: $TaskName" -ForegroundColor Green
Write-Host "  스케줄: 매년 1월 1일 $At"
Write-Host "  launcher: $batPath"
Write-Host "  log: $projectRoot\logs\krx_holiday_batch.log"
Write-Host ""
Write-Host "제거: powershell -File scripts\install_krx_holiday_batch_task.ps1 -Uninstall"
Write-Host "미리보기: python scripts\krx_holiday_batch.py --dry-run"
Write-Host "즉시 실행: $batPath"
Write-Host ""
