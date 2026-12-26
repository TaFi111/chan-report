<#
.SYNOPSIS
    Đăng ký Windows Task Scheduler tự động chạy tiktok_auto_sync.py mỗi khi bật máy (At Log On, trễ 2 phút đợi có mạng).
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\register_tiktok_sync_task.ps1
#>

param(
    [string]$TaskName = "ChannelReporterTikTokSyncOnLogon",
    [int]$DelayMinutes = 2
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RunnerScript = (Resolve-Path (Join-Path $ScriptDir "run_tiktok_sync.ps1")).Path
$WorkingDir = (Resolve-Path (Join-Path $ScriptDir "..")).Path

$Action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$RunnerScript`"" `
    -WorkingDirectory $WorkingDir

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Trigger.Delay = "PT${DelayMinutes}M"

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Tự động tải CSV TikTok Studio cho 3 kênh và git push lên repo private sau khi đăng nhập Windows ($DelayMinutes phút)." `
    -Force | Out-Null

Write-Host "Đã đăng ký Task Scheduler '$TaskName' chạy At Log On (trễ $DelayMinutes phút)." -ForegroundColor Green
Write-Host "Kiểm tra: Get-ScheduledTask -TaskName '$TaskName'"
Write-Host "Chạy thử ngay: Start-ScheduledTask -TaskName '$TaskName'"
