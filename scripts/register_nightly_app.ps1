<#
.SYNOPSIS
  Registers the app's nightly 「全部まとめて」 (scripts\nightly_app.ps1) as a daily task in Task Scheduler
  (-Remove takes it off).

.DESCRIPTION
  - Runs as you, only while you are logged on (no password is stored; the NAS is reached with your logon).
  - If the PC is off or asleep at that time, that night is skipped (it does not start later in the morning,
    so it never takes the GPU while you are using the PC).
  - Stopped after 12 hours at the latest. Each step goes on from where it was, so the next night goes on.
  - The window is hidden. What it did is in DIR\logs\run-all.log; the last result is in DIR\logs\nightly.json.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File E:\Apps\pmm\scripts\register_nightly_app.ps1 -DataDir E:\Apps\pmm\data -Time 03:00
  (Registered from an install's scripts folder, it runs that install's pmm.exe; from the repository's, the
  repository's app\target\release\pmm.exe.)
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
# "...\data\" would escape the quote after it on a command line; "X:" alone means another folder than "X:\"
function Get-ArgumentPath([string]$path) {
  $p = $path.TrimEnd('\')
  if ($p.EndsWith(':')) { return "$p\." }
  return $p
}
$DataDir = Get-ArgumentPath (Resolve-Path -LiteralPath $DataDir).ProviderPath
$project = Split-Path -Parent $PSScriptRoot
$script = Join-Path $PSScriptRoot 'nightly_app.ps1'
$pmm = Join-Path $project 'pmm.exe'  # an install made by scripts\install_app.ps1
if (-not (Test-Path -LiteralPath $pmm)) { $pmm = Join-Path $project 'app\target\release\pmm.exe' }  # the repository
foreach ($p in @($pmm, (Join-Path $DataDir 'pmm.sqlite'))) {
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
