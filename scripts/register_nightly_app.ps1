<#
.SYNOPSIS
  Registers the app's nightly 「全部まとめて」 (scripts\nightly_app.ps1) as a daily task in Task Scheduler
  (-Remove takes it off). The old pmm's task is scripts\register_nightly.ps1 (the way back to the old pmm).

.DESCRIPTION
  - Runs as you, only while you are logged on (no password is stored; the NAS is reached with your logon).
  - If the PC is off or asleep at that time, that night is skipped (it does not start later in the morning,
    so it never takes the GPU while you are using the PC).
  - Stopped after 12 hours at the latest. Each step goes on from where it was, so the next night goes on.
  - The window is hidden. What it did is in DIR\logs\run-all.log; the last result is in DIR\logs\nightly.json.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\register_nightly_app.ps1 -DataDir D:\Tools\pmm-data -Time 03:00
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\register_nightly_app.ps1 -Remove
#>
param(
  [string]$DataDir,
  [string]$Time = '03:00',
  [string]$TaskName = 'pmm 夜間の取り込み（新しいアプリ）',
  [switch]$Remove
)
$ErrorActionPreference = 'Stop'

if ($Remove) {
  Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
  Write-Output "タスク「$TaskName」を外しました。"
  return
}

if (-not $DataDir) { throw '-DataDir に data_dir（pmm.sqlite のあるフォルダ）を指定してください' }
$DataDir = (Resolve-Path -LiteralPath $DataDir).Path
$project = Split-Path -Parent $PSScriptRoot
$script = Join-Path $PSScriptRoot 'nightly_app.ps1'
foreach ($p in @((Join-Path $project 'app\target\release\pmm.exe'), (Join-Path $DataDir 'pmm.sqlite'))) {
  if (-not (Test-Path -LiteralPath $p)) { throw "見つかりません: $p" }
}

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`" -DataDir `"$DataDir`"" `
  -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 12) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
  -Description "pmm の「全部まとめて」を毎晩流す（$DataDir）。記録は data_dir\logs\run-all.log、最後の結果は data_dir\logs\nightly.json" -Force | Out-Null
Write-Output "タスク「$TaskName」を毎日 $Time に登録しました。今すぐ試すには: Start-ScheduledTask -TaskName '$TaskName'"
