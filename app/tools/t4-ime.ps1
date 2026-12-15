# Renames a row of the fake tree in `pmm --check` with the Microsoft IME, typing real keys (M1 plan A2
# and A7), and reads what the name input received from ime.jsonl in the results folder. Also finds the
# IME candidate window while the candidate list is open and checks that it is near the input, not in a
# corner of the screen (M0 results 7.1).
# Usage: pwsh -NoProfile -File app\tools\t4-ime.ps1 -Exe <path to pmm.exe> [-Results <folder>] [-Shots <screenshot prefix>]
# Keys are sent only while the pmm window is in front. Renames only the fake tree in memory.
param(
  [Parameter(Mandatory)][string]$Exe,
  [string]$Results,
  [string]$Shots
)
. (Join-Path $PSScriptRoot 'common.ps1')
if (-not $Results) { $Results = $PmmDefaultResults }
$log = Join-Path $Results 'ime.jsonl'
$start = @(Get-Content $log -ErrorAction SilentlyContinue).Count
$app = Start-PmmCheck $Exe @('--no-mini', '--results', $Results)
$main = Get-PmmWindow $PmmMainTitle $app.Id | Select-Object -First 1
$h = $main.H

function Keys([string]$Label, [object[]]$Seq) {
  if ([PmmWin]::GetForegroundWindow() -ne $h) {
    if (-not (Set-PmmFront $h)) { throw 'pmm の窓が前に出ませんでした' }
  }
  foreach ($k in $Seq) {
    if ($k -is [string]) { [PmmWin]::Unicode($k) } else { [PmmWin]::Vk([uint16]$k) }
    Start-Sleep -Milliseconds 120
  }
  Start-Sleep -Milliseconds 500
  Write-Host "  送った: $Label"
}
function Shot([string]$Name) {
  if ($Shots) { & (Join-Path $PSScriptRoot 'capture-window.ps1') -ProcessId $app.Id -Out "$Shots-$Name" | ForEach-Object { Write-Host "    $Name $_" } }
}
# The other visible windows of the pmm process while the candidate list is open: the IME's.
function Check-Candidates {
  $m = Get-PmmWindow $PmmMainTitle $app.Id | Select-Object -First 1
  $others = foreach ($w in [PmmWin]::Find([uint32[]]@($app.Id))) {
    if ($w -eq $m.H) { continue }
    $r = New-Object PmmWin+R; [void][PmmWin]::GetWindowRect($w, [ref]$r)
    if (($r.Ri - $r.L) -gt 1 -and ($r.B - $r.T) -gt 1) { $r }
  }
  if (-not $others) { Write-Host '  ?   候補の窓が見つかりませんでした（IME の設定によっては出ません）'; return }
  foreach ($r in $others) {
    $dx = $r.L - $m.L; $dy = $r.T - $m.T
    $inside = $r.L -ge $m.L -and $r.L -lt ($m.L + $m.W) -and $r.T -ge $m.T -and $r.T -lt ($m.T + $m.Hh)
    $mark = if ($inside) { 'OK' } else { 'NG' }
    Write-Host ("  {0}  候補の窓: 窓の左上から ({1},{2}) 大きさ {3}x{4}（入力欄は窓の上の方の 1 行目）" -f $mark, $dx, $dy, ($r.Ri - $r.L), ($r.B - $r.T))
  }
}
$IME_ON = 0x16; $IME_OFF = 0x1A; $F2 = 0x71; $ENTER = 0x0D; $ESC = 0x1B; $SPACE = 0x20; $BACK = 0x08; $LEFT = 0x25
function Letters([string]$s) { @($s.ToUpper().ToCharArray() | ForEach-Object { [int]$_ }) }
$odd = "😀$([char]::ConvertFromUtf32(0x20BB7))か$([char]0x3099)👨$([char]0x200D)👩$([char]0x200D)👧"

try {
  if (-not (Set-PmmFront $h)) { throw 'pmm の窓が前に出ませんでした' }
  Keys 'IME オフ、T（木へ）' @($IME_OFF, 0x54)
  Keys 'F2（いちばん上の行の名前を変える）' @($F2)
  Keys 'IME オン、n i h o n' (@($IME_ON) + (Letters 'nihon'))
  Shot 'composing'
  Keys 'Space（変換）' @($SPACE)
  Keys 'Space（候補の一覧を開く。2 つ目の候補へ移る）' @($SPACE)
  Check-Candidates
  Shot 'candidates'
  Keys 'Enter（変換を確定。まだ名前は変わらない）' @($ENTER)
  Keys 'Enter（名前を決める）' @($ENTER)
  Keys 'F2、k a' (@($F2) + (Letters 'ka'))
  Keys 'Esc（変換を取り消す）' @($ESC)
  Keys 'Esc（名前の変更を取り消す）' @($ESC)
  Keys 'IME オフ、F2、絵文字・サロゲートペアの漢字・濁点・ZWJ の家族' @($IME_OFF, $F2, $odd)
  Keys 'Backspace（家族の絵文字をまとめて）' @($BACK)
  Keys '←（か + 濁点を 1 文字としてまたぐ）' @($LEFT)
  Keys 'Backspace（サロゲートペアの漢字）' @($BACK)
  Shot 'unicode'
  Keys 'Enter（名前を決める）' @($ENTER)
  # The same characters again, pasted instead of typed (the clipboard is put back afterwards).
  $saved = Get-Clipboard -Raw
  try {
    Set-Clipboard -Value $odd
    Keys 'F2、Ctrl+V（同じ文字を貼る）' @($F2)
    [PmmWin]::Ctrl(0x56); Start-Sleep -Milliseconds 500
    Keys 'Backspace、←、Backspace（上と同じ）' @($BACK, $LEFT, $BACK)
    Keys 'Enter（名前を決める）' @($ENTER)
  } finally {
    if ($null -ne $saved) { Set-Clipboard -Value $saved } else { Set-Clipboard -Value $null }
  }
} finally {
  Stop-PmmCheck $app
}
'--- ime.jsonl（新しい行） ---'
Get-Content $log -Encoding utf8 | Select-Object -Skip $start | ForEach-Object {
  $j = $_ | ConvertFrom-Json
  if ($j.event -eq 'tree') { "tree: $($j.status) / name=$($j.name)" }
  else { "{0,-14} text=「{1}」 marked={2} cursor16={3}" -f $j.event, $j.text, $(if ($null -ne $j.marked) { "「$($j.marked)」" } else { '-' }), $j.cursor16 }
}
