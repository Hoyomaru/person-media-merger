# Runs the app's 「全部まとめて」 unattended: pmm.exe --data-dir DIR --run-all (scan → analysis → roles → persons →
# candidates → frame-grab search; nothing is moved). The nightly task made by scripts\register_nightly_app.ps1 calls this.
#   powershell -ExecutionPolicy Bypass -File scripts\nightly_app.ps1 -DataDir E:\Apps\pmm\data
# - In an install (scripts\install_app.ps1) it runs the pmm.exe next to its scripts folder; in the repository,
#   app\target\release\pmm.exe.
# - What it did is in DIR\logs\run-all.log (the workers' own log in DIR\logs\worker.log).
# - It does not start while the app is open (the owner may be moving files; a scan meanwhile could cross a move). The app
#   sees that in nightly.json, and runs the same steps itself once nobody has touched the PC for 10 minutes.
# - If a step stops, a message is shown to the logged-on user (msg.exe) with the log's place.
# - The result of the last run is kept in DIR\logs\nightly.json.
# - It does not start while scripts\install_app.ps1 is putting in another version, or has stopped halfway.
param([Parameter(Mandatory = $true)][string]$DataDir)
$ErrorActionPreference = 'Stop'
# "...\data\" would escape the quote after it on a command line; "X:" alone means another folder than "X:\"
function Get-ArgumentPath([string]$path) {
  $p = $path.TrimEnd('\')
  if ($p.EndsWith(':')) { return "$p\." }
  return $p
}
$DataDir = Get-ArgumentPath $DataDir
$project = Split-Path -Parent $PSScriptRoot
$pmm = Join-Path $project 'pmm.exe'  # an install made by scripts\install_app.ps1
if (-not (Test-Path -LiteralPath $pmm)) { $pmm = Join-Path $project 'app\target\release\pmm.exe' }  # the repository
$logs = Join-Path $DataDir 'logs'
$statePath = Join-Path $logs 'nightly.json'
$logPath = Join-Path $logs 'run-all.log'

function Save-State([string]$status, [int]$code, [string]$note) {
  # on a full disk this fails too: the message still has to come
  try {
    New-Item -ItemType Directory -Force -Path $logs | Out-Null
    $o = [ordered]@{ at = (Get-Date).ToString('s'); status = $status; exit_code = $code; note = $note }
    [IO.File]::WriteAllText($statePath, ($o | ConvertTo-Json), (New-Object Text.UTF8Encoding $false))
  } catch { Write-Output "nightly.json を書けません: $_" }
}
function Show-Message([string]$text) {
  try { & msg.exe $env:USERNAME /TIME:86400 $text } catch { }
}

$open = @(Get-CimInstance Win32_Process -Filter "Name = 'pmm.exe'" |
  Where-Object { $_.CommandLine -notmatch '--run-all' })
if ($open.Count) {
  Save-State 'skipped' 0 "pmm が開いていたため、アプリに任せました（10 分間だれもさわらなければ、アプリが取り込みます。pid $($open.ProcessId -join ', ')）"
  exit 0
}

if (Test-Path -LiteralPath (Join-Path $project 'installing.json')) {
  Save-State 'failed' 2 "pmm の入れ直しの途中か、途中で止まっています: $project"
  Show-Message "pmm の夜間の取り込みを始められませんでした。pmm の入れ直しが途中で止まっています。scripts\install_app.ps1 をもう一度流してください: $project"
  exit 2
}

if (-not (Test-Path -LiteralPath $pmm)) {
  Save-State 'failed' 2 "pmm.exe が見つかりません: $pmm"
  Show-Message "pmm の夜間の取り込みを始められませんでした。pmm.exe が見つかりません: $pmm"
  exit 2
}

$p = Start-Process -FilePath $pmm -ArgumentList @('--data-dir', "`"$DataDir`"", '--run-all') `
  -WorkingDirectory $project -WindowStyle Hidden -Wait -PassThru
$code = $p.ExitCode
if ($code -eq 0) {
  Save-State 'ok' 0 "記録: $logPath"
} elseif ($code -eq 6) {
  Save-State 'skipped' 6 "別のワーカーが動いていたため、途中で止めました。記録: $logPath"
} elseif ($code -eq 3) {
  Save-State 'failed' 3 "NAS に届かなかったため、走査で止めました。記録: $logPath"
  Show-Message "pmm の夜間の取り込みは、NAS に届かなかったので止まりました。`n記録: $logPath`nつながることを確かめてから、「処理」画面の「全部まとめて」で、もう一度流せます。"
} elseif ($code -eq 7) {
  Save-State 'failed' 7 "ディスクに書けないため、止めました。空きを確かめてください。記録: $logPath"
  Show-Message "pmm の夜間の取り込みは、ディスクに書けないので止まりました。空きを確かめてください: $DataDir`n記録: $logPath`n空きを作ってから、「処理」画面の「全部まとめて」で、もう一度流せます。"
} else {
  Save-State 'failed' $code "記録: $logPath"
  Show-Message "pmm の夜間の取り込みが止まりました（終了コード $code）。`n記録: $logPath`n「処理」画面の「全部まとめて」で、もう一度流せます。"
}
exit $code
