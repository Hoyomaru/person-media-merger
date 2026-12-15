# Drags items from Explorer onto the grid of `pmm --check` with the real mouse (M1 plan A4 and A7), and
# reads what pmm received from drop.jsonl in the results folder.
# Usage: pwsh -NoProfile -File app\tools\t5-drop.ps1 -Exe <path to pmm.exe> [-Results <folder>]
# Opens Explorer only on %TEMP%\pmm-m1\explorer (the fake folders; `pmm --make-data` makes them) and
# closes it after. Item positions come from UI Automation of that one Explorer window; no screenshots.
param(
  [Parameter(Mandatory)][string]$Exe,
  [string]$Results
)
. (Join-Path $PSScriptRoot 'common.ps1')
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class PmmMouse {
  [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr v);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, int x, int y, uint d, IntPtr e);
  [DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte sc, uint f, IntPtr e);
}
"@
[void][PmmMouse]::SetProcessDpiAwarenessContext([IntPtr]-4)  # per-monitor v2: UIA and the cursor in physical pixels
if (-not $Results) { $Results = $PmmDefaultResults }
$fix = Join-Path $env:TEMP 'pmm-m1\explorer'
if (-not (Test-Path (Join-Path $fix 'manifest.txt'))) { throw "作り物のフォルダがありません（先に $Exe --make-data）" }
$dropLog = Join-Path $Results 'drop.jsonl'
$shell = New-Object -ComObject Shell.Application

function Open-Explorer([string]$Path) {
  $before = @($shell.Windows() | ForEach-Object { try { [int64]$_.HWND } catch { 0 } })
  Start-Process explorer.exe -ArgumentList "`"$Path`""
  for ($i = 0; $i -lt 100; $i++) {
    Start-Sleep -Milliseconds 100
    foreach ($w in $shell.Windows()) {
      try { $h = [int64]$w.HWND; $f = $w.Document.Folder.Self.Path } catch { continue }
      if ($before -notcontains $h -and $f -eq $Path) { return $w }
    }
  }
  throw "エクスプローラーで $Path を開けませんでした"
}
function Go($w, [string]$Path) {
  $w.Navigate2($Path)
  for ($i = 0; $i -lt 50; $i++) { Start-Sleep -Milliseconds 100; try { if ($w.Document.Folder.Self.Path -eq $Path) { Start-Sleep -Milliseconds 600; return } } catch {} }
  throw "$Path へ移れませんでした"
}
function Select-Names($w, [string[]]$Names) {
  $doc = $w.Document
  $i = 0
  foreach ($n in $Names) {
    $item = $doc.Folder.ParseName($n)
    $flags = 1 + 8 + $(if ($i -eq 0) { 4 + 16 } else { 0 })
    $doc.SelectItem($item, $flags); $i++
  }
  Start-Sleep -Milliseconds 400
}
function Item-Center([IntPtr]$h, [string]$Name) {
  $root = [System.Windows.Automation.AutomationElement]::FromHandle($h)
  $short = [IO.Path]::GetFileNameWithoutExtension($Name)
  $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::ListItem)
  foreach ($e in $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)) {
    $n = $e.Current.Name
    if ($n -eq $Name -or $n -eq $short) {
      $r = $e.Current.BoundingRectangle
      return @([int]($r.X + [Math]::Min(40, $r.Width / 2)), [int]($r.Y + $r.Height / 2))
    }
  }
  throw "画面に見つかりません: $Name"
}
function Drag([int[]]$From, [int[]]$To) {
  [void][PmmMouse]::SetCursorPos($From[0], $From[1]); Start-Sleep -Milliseconds 150
  [PmmMouse]::mouse_event(0x0002, 0, 0, 0, [IntPtr]::Zero)  # left down
  Start-Sleep -Milliseconds 150
  for ($s = 1; $s -le 30; $s++) {
    $x = [int]($From[0] + ($To[0] - $From[0]) * $s / 30); $y = [int]($From[1] + ($To[1] - $From[1]) * $s / 30)
    [void][PmmMouse]::SetCursorPos($x, $y); Start-Sleep -Milliseconds 25
  }
  Start-Sleep -Milliseconds 400
  [PmmMouse]::mouse_event(0x0004, 0, 0, 0, [IntPtr]::Zero)  # left up
  Start-Sleep -Milliseconds 1200
}
function Last-Drop {
  $l = Get-Content $dropLog -Encoding utf8 -ErrorAction SilentlyContinue | Select-Object -Last 1
  if ($l) { $l | ConvertFrom-Json } else { $null }
}

$app = Start-PmmCheck $Exe @('--no-mini', '--results', $Results)
$appH = (Get-PmmWindow $PmmMainTitle $app.Id | Select-Object -First 1).H
[void][PmmWin]::SetWindowPos($appH, [IntPtr]::Zero, 960, 40, 900, 760, 0x0004)
$w = Open-Explorer (Join-Path $fix '日本語のフォルダ')
$exH = [IntPtr][int64]$w.HWND
[void][PmmWin]::SetWindowPos($exH, [IntPtr]::Zero, 20, 40, 900, 760, 0x0004)
$target = @(1400, 500)
$failed = 0

$cases = @(
  @{ Label = '日本語の名前のファイル 3 件'; Dir = '日本語のフォルダ'; Names = @('写真 001.jpg', '写真 002.jpg', '写真 003.jpg') },
  @{ Label = '空白入り・先頭が空白'; Dir = '空白 入り の 名前'; Names = @('動画 a b.mp4', ' 先頭に空白.jpg') },
  @{ Label = '絵文字・ZWJ・濁点のフォルダ'; Dir = "絵文字😀と濁点か$([char]0x3099)"; Names = @('顔 😀.jpg', "家族👨$([char]0x200D)👩$([char]0x200D)👧.jpg") },
  @{ Label = 'サロゲートペアの漢字'; Dir = "サロゲート$([char]::ConvertFromUtf32(0x20BB7))野家"; Names = @("$([char]::ConvertFromUtf32(0x20BB7)).jpg") },
  @{ Label = 'フォルダ 6 つ'; Dir = ''; Names = @('日本語のフォルダ', '空白 入り の 名前', "絵文字😀と濁点か$([char]0x3099)", '全角　ＡＢＣ（１）', '千件', '長いパス') },
  @{ Label = '千件（Ctrl+A）'; Dir = '千件'; Names = @('ALL') },
  @{ Label = '260 文字超のファイル 2 件'; Dir = 'LONG'; Names = @('奥の写真 01.jpg', '奥の写真 02.jpg') }
)
try {
  foreach ($c in $cases) {
    if ($c.Dir -eq 'LONG') {
      $dir = (Get-ChildItem (Join-Path $fix '長いパス') -Recurse -Directory | Sort-Object { $_.FullName.Length } -Descending | Select-Object -First 1).FullName
    } elseif ($c.Dir) { $dir = Join-Path $fix $c.Dir } else { $dir = $fix }
    try { Go $w $dir } catch {
      # Explorer may report a long folder by its 8.3 name; accept any change of folder.
      if ($c.Dir -ne 'LONG') { throw }
    }
    if (-not (Set-PmmFront $exH)) { "NG  $($c.Label): エクスプローラーが前に出ませんでした"; $failed++; continue }
    if ($c.Names[0] -eq 'ALL') {
      Select-Names $w @('0001.jpg')
      [PmmMouse]::keybd_event(0x11, 0, 0, [IntPtr]::Zero); [PmmMouse]::keybd_event(0x41, 0, 0, [IntPtr]::Zero)
      [PmmMouse]::keybd_event(0x41, 0, 2, [IntPtr]::Zero); [PmmMouse]::keybd_event(0x11, 0, 2, [IntPtr]::Zero)
      Start-Sleep -Milliseconds 600
      $grab = '0001.jpg'
    } else {
      Select-Names $w $c.Names
      $grab = $c.Names[0]
    }
    $sel = $w.Document.SelectedItems().Count
    $before = Last-Drop
    Drag (Item-Center $exH $grab) $target
    $d = Last-Drop
    if ($null -eq $d -or ($before -and ($d | ConvertTo-Json -Compress) -eq ($before | ConvertTo-Json -Compress))) {
      "NG  $($c.Label): 何も落ちませんでした（選択 $sel）"; $failed++; continue
    }
    $ok = ($d.count -eq $sel) -and ($d.exists -eq $d.count) -and ($d.in_manifest -eq $d.count)
    if (-not $ok) { $failed++ }
    "{0}  {1}: 選択 {2} / 受け取り {3}（フォルダ {4}・ファイル {5}）実在 {6} 一覧と一致 {7} 260 文字超 {8} 最長 {9} 短い名前を直した {10} 管理者 {11}" -f `
      $(if ($ok) { 'OK' } else { 'NG' }), $c.Label, $sel, $d.count, $d.dirs, $d.files, $d.exists, $d.in_manifest, $d.over_260, $d.max_utf16_len, $d.short_names, $d.elevated
    if (-not $ok) { $d.paths | Where-Object { $_ } | Select-Object -First 3 | ForEach-Object { "     $_" } }
  }
} finally {
  try { $w.Quit() } catch {}
  Stop-PmmCheck $app
}
if ($failed) { "NG が $failed 件"; exit 1 } else { 'すべて OK' }
