<#
.SYNOPSIS
  Registers the nightly `pmm update` (scripts\nightly_update.ps1) as a daily task in Task Scheduler (-Remove takes it off).

.DESCRIPTION
  - Runs as you, only while you are logged on (no password is stored; the NAS is reached with your logon).
  - If the PC is off or asleep at that time, that night is skipped (it does not start later in the morning,
    so it never takes the GPU while you are using the PC).
  - Stopped after 12 hours at the latest. Each step of pmm update resumes where it was, so the next night goes on.
  - The window is hidden. What it printed is in data_dir\logs\pmm-YYYYMMDD.log; the last result is in .pmm-nightly.json.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\register_nightly.ps1 -Time 03:00
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\register_nightly.ps1 -Remove
#>
param(
  [string]$Time = '03:00',
  [string]$TaskName = 'pmm 夜間の取り込み',
  [switch]$Remove
)
$ErrorActionPreference = 'Stop'

if ($Remove) {
  Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
  Write-Output "タスク「$TaskName」を外しました。"
  return
}

$project = Split-Path -Parent $PSScriptRoot
$script = Join-Path $PSScriptRoot 'nightly_update.ps1'
foreach ($p in @((Join-Path $project '.venv\Scripts\pmm.exe'), (Join-Path $project 'config.toml'))) {
  if (-not (Test-Path -LiteralPath $p)) { throw "見つかりません: $p（README のインストールを先に済ませてください）" }
}

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`"" -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 12) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
  -Description "pmm update を毎晩動かす（$project）。記録は data_dir\logs、最後の結果は .pmm-nightly.json" -Force | Out-Null
Write-Output "タスク「$TaskName」を毎日 $Time に登録しました。今すぐ試すには: Start-ScheduledTask -TaskName '$TaskName'"
