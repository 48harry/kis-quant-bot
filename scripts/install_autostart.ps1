# 윈도우 로그온 시 대시보드 서버를 자동 실행하는 작업 스케줄러 작업을 등록/해제한다.
#   등록:  powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1              (모의투자)
#          powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Env real    (실전투자)
#   해제:  위 명령 뒤에 -Uninstall
# 봇 자체는 대시보드에서 시작한다 (모의투자라면 .env 의 AUTO_START_BOT=1 로 자동 시작 가능, 실전은 불가).
# 이 파일은 UTF-8 BOM 으로 저장해야 한다 (Windows PowerShell 5.1 은 BOM 없는 파일의 한글을 깨뜨린다).
param([switch]$Uninstall, [ValidateSet("demo", "real")][string]$Env = "demo")

$TaskName = "QuantTradingDashboard-$Env"
$Root = Split-Path -Parent $PSScriptRoot
$Bat = Join-Path $Root "run_dashboard.bat"
$Port = if ($Env -eq "real") { 8101 } else { 8100 }

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Output "작업 '$TaskName' 을 해제했습니다."
    } else {
        Write-Output "등록된 작업 '$TaskName' 이 없습니다."
    }
    exit 0
}

if (-not (Test-Path $Bat)) { throw "실행 파일을 찾을 수 없습니다: $Bat" }

# NO_PAUSE=1: 오류 시 "아무 키나 누르십시오" 에서 멈추지 않고 종료 → 아래 재시작 설정이 동작한다
$Action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c set NO_PAUSE=1&& `"$Bat`" $Env" -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Description "KIS 자동매매 대시보드 ($Env, http://127.0.0.1:$Port)" -Force | Out-Null
Write-Output "작업 '$TaskName' 을 등록했습니다. 다음 로그온부터 자동 실행됩니다. 지금 실행: Start-ScheduledTask $TaskName"
