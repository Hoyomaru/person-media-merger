# Runs `pmm update` unattended (the nightly task made by scripts\register_nightly.ps1 calls this).
#   powershell -ExecutionPolicy Bypass -File scripts\nightly_update.ps1
# - What it printed is in the run log (data_dir\logs\pmm-YYYYMMDD.log), like any pmm update.
# - It does not start when another long pmm command (update / analyze / scan …) is already running.
# - If it stops with an error, a message is shown to the logged-on user (msg.exe) with the log's place.
# - The result of the last run is kept in .pmm-nightly.json in the project folder (not in git).
param([string]$Config = 'config.toml')
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $project
$pmm = Join-Path $project '.venv\Scripts\pmm.exe'
$python = Join-Path $project '.venv\Scripts\python.exe'
$statePath = Join-Path $project '.pmm-nightly.json'

function Save-State([string]$status, [int]$code, [string]$note) {
  $o = [ordered]@{ at = (Get-Date).ToString('s'); status = $status; exit_code = $code; note = $note }
  [IO.File]::WriteAllText($statePath, ($o | ConvertTo-Json), (New-Object Text.UTF8Encoding $false))
}
function Show-Message([string]$text) {
  try { & msg.exe $env:USERNAME /TIME:86400 $text } catch { }
}

# where today's log is (from the settings, so a changed data_dir is followed)
$logHint = 'data_dir\logs\pmm-' + (Get-Date -Format 'yyyyMMdd') + '.log'
try {
  $dataDir = & $python -c "import sys; from pmm.cli import _load_settings; print(_load_settings(sys.argv[1]).data_dir)" $Config
  if ($LASTEXITCODE -eq 0 -and $dataDir) { $logHint = Join-Path $dataDir ('logs\pmm-' + (Get-Date -Format 'yyyyMMdd') + '.log') }
} catch { }

# another long pmm command already running: leave it alone (two at once would compete for the GPU and the NAS)
$long = 'update|analyze|scan|dups|framegrab|people|pre|lookup|tags|measure'
$busy = @(Get-CimInstance Win32_Process -Filter "Name = 'pmm.exe' OR Name = 'python.exe'" |
  Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -match "pmm(\.exe)?""?\s+($long)\b" })
if ($busy.Count) {
  Save-State 'skipped' 0 "別の pmm が動いていたため、始めませんでした（pid $($busy.ProcessId -join ', ')）"
  exit 0
}

if (-not (Test-Path -LiteralPath $pmm)) {
  Save-State 'failed' 2 "pmm.exe が見つかりません: $pmm"
  Show-Message "pmm の夜間の取り込みを始められませんでした。pmm.exe が見つかりません: $pmm"
  exit 2
}

& $pmm update --config $Config
$code = $LASTEXITCODE
if ($code -eq 0) {
  Save-State 'ok' 0 "記録: $logHint"
} else {
  Save-State 'failed' $code "記録: $logHint"
  Show-Message "pmm の夜間の取り込み（pmm update）が止まりました（終了コード $code）。`n記録: $logHint`nもう一度 pmm update を実行すると続きから進みます。"
}
exit $code
