# T5 check: drag items from Explorer onto the spike's grid with the real mouse, and read
# what the spike received (%TEMP%\pmm-m0\results\drop.jsonl).
# Usage: pwsh -NoProfile -File scripts\t5-drop.ps1 <path to m0-gpui.exe>
# Opens Explorer only on %TEMP%\pmm-m0\explorer (the fake folders) and closes it after.
# Item positions come from UI Automation of that one Explorer window; no screenshots.
param([string]$Exe)
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class T5 {
  [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr v);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, int x, int y, uint d, IntPtr e);
  [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr a, int x, int y, int w, int hh, uint f);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte sc, uint f, IntPtr e);
  [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L, T, Ri, B; }
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
  public delegate bool EnumProc(IntPtr h, IntPtr p);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc f, IntPtr p);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  public static IntPtr Biggest(uint pid) {
    IntPtr best = IntPtr.Zero; int area = 0;
    EnumWindows((h, p) => { uint wp; GetWindowThreadProcessId(h, out wp);
      if (wp == pid && IsWindowVisible(h)) { R r; GetWindowRect(h, out r);
        int a = (r.Ri - r.L) * (r.B - r.T); if (a > area) { area = a; best = h; } }
      return true; }, IntPtr.Zero);
    return best;
  }
}
"@
[void][T5]::SetProcessDpiAwarenessContext([IntPtr]-4)  # per-monitor v2: UIA and the cursor in physical pixels
$fix = Join-Path $env:TEMP 'pmm-m0\explorer'
$dropLog = Join-Path $env:TEMP 'pmm-m0\results\drop.jsonl'
$shell = New-Object -ComObject Shell.Application

function Front([IntPtr]$h) {
  for ($i = 0; $i -lt 5; $i++) {
    [T5]::keybd_event(0x12, 0, 0, [IntPtr]::Zero); [T5]::keybd_event(0x12, 0, 2, [IntPtr]::Zero)
    [void][T5]::SetForegroundWindow($h); Start-Sleep -Milliseconds 400
    if ([T5]::GetForegroundWindow() -eq $h) { return $true }
  }
  $false
}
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
  throw "Explorer did not open $Path"
}
function Go($w, [string]$Path) {
  $w.Navigate2($Path)
  for ($i = 0; $i -lt 50; $i++) { Start-Sleep -Milliseconds 100; try { if ($w.Document.Folder.Self.Path -eq $Path) { Start-Sleep -Milliseconds 600; return } } catch {} }
  throw "could not navigate to $Path"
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
  throw "item not found on screen: $Name"
}
function Drag([int[]]$From, [int[]]$To) {
  [void][T5]::SetCursorPos($From[0], $From[1]); Start-Sleep -Milliseconds 150
  [T5]::mouse_event(0x0002, 0, 0, 0, [IntPtr]::Zero)  # left down
  Start-Sleep -Milliseconds 150
  for ($s = 1; $s -le 30; $s++) {
    $x = [int]($From[0] + ($To[0] - $From[0]) * $s / 30); $y = [int]($From[1] + ($To[1] - $From[1]) * $s / 30)
    [void][T5]::SetCursorPos($x, $y); Start-Sleep -Milliseconds 25
  }
  Start-Sleep -Milliseconds 400
  [T5]::mouse_event(0x0004, 0, 0, 0, [IntPtr]::Zero)  # left up
  Start-Sleep -Milliseconds 1200
}
function Last-Drop {
  $l = Get-Content $dropLog -Encoding utf8 -ErrorAction SilentlyContinue | Select-Object -Last 1
  if ($l) { $l | ConvertFrom-Json } else { $null }
}

$app = Start-Process $Exe -ArgumentList '--mini', 'none' -PassThru
Start-Sleep -Seconds 4
$appH = [T5]::Biggest([uint32]$app.Id)
[void][T5]::SetWindowPos($appH, [IntPtr]::Zero, 960, 40, 900, 760, 0x0004)
$w = Open-Explorer (Join-Path $fix '日本語のフォルダ')
$exH = [IntPtr][int64]$w.HWND
[void][T5]::SetWindowPos($exH, [IntPtr]::Zero, 20, 40, 900, 760, 0x0004)
$target = @(1400, 500)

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
    if (-not (Front $exH)) { "NG  $($c.Label): Explorer did not come to the front"; continue }
    if ($c.Names[0] -eq 'ALL') {
      Select-Names $w @('0001.jpg')
      [T5]::keybd_event(0x11, 0, 0, [IntPtr]::Zero); [T5]::keybd_event(0x41, 0, 0, [IntPtr]::Zero)
      [T5]::keybd_event(0x41, 0, 2, [IntPtr]::Zero); [T5]::keybd_event(0x11, 0, 2, [IntPtr]::Zero)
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
      "NG  $($c.Label): nothing dropped (selected $sel)"; continue
    }
    $ok = ($d.count -eq $sel) -and ($d.exists -eq $d.count) -and ($d.in_manifest -eq $d.count)
    "{0}  {1}: 選択 {2} / 受け取り {3}（フォルダ {4}・ファイル {5}）実在 {6} 一覧と一致 {7} 260 文字超 {8} 最長 {9} 短い名前を直した {10} 管理者 {11}" -f `
      $(if ($ok) { 'OK' } else { 'NG' }), $c.Label, $sel, $d.count, $d.dirs, $d.files, $d.exists, $d.in_manifest, $d.over_260, $d.max_utf16_len, $d.short_names, $d.elevated
    if (-not $ok) { $d.paths | Where-Object { $_ } | Select-Object -First 3 | ForEach-Object { "     $_" } }
  }
} finally {
  try { $w.Quit() } catch {}
  [void][T5]::PostMessage($appH, 0x10, [IntPtr]::Zero, [IntPtr]::Zero)
  [void]$app.WaitForExit(5000)
}
