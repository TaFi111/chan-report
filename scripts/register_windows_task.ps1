<#
.SYNOPSIS
    Đăng ký Windows Task Scheduler tự động chạy Channel Reporter lúc 20:00 hằng ngày.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\register_windows_task.ps1
#>

param(
    [string]$TaskName = "ChannelReporterDaily20h",
    [string]$RunTime = "20:00"
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RunnerScript = (Resolve-Path (Join-Path $ScriptDir "run_daily.ps1")).Path
$WorkingDir = (Resolve-Path (Join-Path $ScriptDir "..")).Path

$Action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$RunnerScript`"" `
    -WorkingDirectory $WorkingDir

$Trigger = New-ScheduledTaskTrigger -Daily -At $RunTime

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
    -Description "Tự động thu thập thông số YouTube + TikTok CSV, phân tích bằng Gemini và gửi Telegram lúc 20:00 hằng ngày." `
    -Force | Out-Null

Write-Host "Đã đăng ký Task Scheduler '$TaskName' chạy lúc $RunTime hằng ngày." -ForegroundColor Green
Write-Host "Kiểm tra nhanh bằng lệnh: Get-ScheduledTask -TaskName '$TaskName'"
Write-Host "Chạy thử ngay bằng lệnh: Start-ScheduledTask -TaskName '$TaskName'"
