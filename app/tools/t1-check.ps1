# Checks the small window of `pmm --check` (M1 plan A5 and A7): it is topmost, its place is saved and
# comes back on the next start, and a saved place off every monitor is moved back onto the primary one.
# Usage: pwsh -NoProfile -File app\tools\t1-check.ps1 -Exe <path to pmm.exe> [-Title <small window title>] [-Store <window store file>]
# The store defaults to %TEMP%\pmm-m1\window.json (never the real %APPDATA%\pmm\window.json); it is
# emptied at the start.
param(
  [Parameter(Mandatory)][string]$Exe,
  [string]$Title,
  [string]$Store = (Join-Path $env:TEMP 'pmm-m1\window.json')
)
. (Join-Path $PSScriptRoot 'common.ps1')
if (-not $Title) { $Title = $PmmMiniTitle }
$name = 'check-mini'  # the small window's entry in the store (check.rs)
$failed = 0

function Get-Mini($p) {
  for ($i = 0; $i -lt 30; $i++) {
    $m = Get-PmmWindow $Title $p.Id | Select-Object -First 1
    if ($m) { return $m }
    Start-Sleep -Milliseconds 100
  }
  throw "小窓「$Title」が見つかりません"
}
function Show($m) { "  小窓: $($m.L),$($m.T) $($m.W)x$($m.Hh) 常に手前=$($m.Top)" }
function Expect([bool]$ok, [string]$what) {
  if ($ok) { "  OK  $what" } else { "  NG  $what"; $script:failed++ }
}
function Start-App { Start-PmmCheck $Exe @('--window-store', $Store) }

Remove-Item $Store -ErrorAction SilentlyContinue
'1) 初めての起動（保存なし）'
$p = Start-App
$m = Get-Mini $p; Show $m
Expect $m.Top '常に手前'
'2) 小窓を 500,300・250x420 へ動かす（引きずったつもり）'
[void][PmmWin]::SetWindowPos($m.H, [IntPtr]::Zero, 500, 300, 250, 420, 0x0014)  # NOZORDER|NOACTIVATE
Start-Sleep -Milliseconds 800
$saved = (Get-Content $Store -Raw -ErrorAction SilentlyContinue | ConvertFrom-Json).$name
"  保存: $($saved | ConvertTo-Json -Compress)"
Expect ($saved.left -eq 500 -and $saved.top -eq 300 -and ($saved.right - $saved.left) -eq 250) '動かした位置が保存された'
Stop-PmmCheck $p
'3) 起動し直す: 位置が戻る'
$p = Start-App
$m = Get-Mini $p; Show $m
Expect ($m.L -eq 500 -and $m.T -eq 300 -and $m.W -eq 250 -and $m.Hh -eq 420) '同じ位置と大きさ'
Expect $m.Top '常に手前'
Stop-PmmCheck $p
'4) どの画面にも入らない位置が保存されている: 主画面へ戻る'
@{ $name = @{ left = 20000; top = 20000; right = 20250; bottom = 20420 } } | ConvertTo-Json | Set-Content $Store -Encoding utf8
$p = Start-App
$m = Get-Mini $p; Show $m
Add-Type -AssemblyName System.Windows.Forms
$work = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
Expect ($m.L -ge $work.Left -and $m.T -ge $work.Top -and ($m.L + $m.W) -le $work.Right -and ($m.T + $m.Hh) -le $work.Bottom) "主画面の作業領域（$($work.Left),$($work.Top)-$($work.Right),$($work.Bottom)）の中"
Expect $m.Top '常に手前'
Stop-PmmCheck $p
if ($failed) { "NG が $failed 件"; exit 1 } else { 'すべて OK' }
