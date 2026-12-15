# Lists, and captures with PrintWindow, every visible top-level window of the running `pmm --check`,
# even when other windows cover them. The IME candidate window shows up here too, as a window of the
# pmm process (M0 results 7.1). Prints each window's title, rectangle and topmost flag.
# Usage: pwsh -NoProfile -File app\tools\capture-window.ps1 [-Title <a window title of the process>] [-ProcessId <id>] [-Out <prefix>]
# Writes <prefix>-0.png, -1.png, ... (without -Out it only lists the windows).
param([string]$Title, [int]$ProcessId, [string]$Out)
. (Join-Path $PSScriptRoot 'common.ps1')
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class PmmCapture {
  [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr hdc, uint f);
}
"@
if (-not $Title) { $Title = $PmmMainTitle }
if (-not $ProcessId) {
  $w = Get-PmmWindow $Title | Select-Object -First 1
  if (-not $w) { throw "窓「$Title」が見つかりません（pmm --check を起動してください）" }
  $p = 0; [void][PmmWin]::GetWindowThreadProcessId($w.H, [ref]$p); $ProcessId = $p
}
$i = 0
foreach ($h in [PmmWin]::Find([uint32[]]@($ProcessId))) {
  $r = New-Object PmmWin+R; [void][PmmWin]::GetWindowRect($h, [ref]$r)
  $w = $r.Ri - $r.L; $hh = $r.B - $r.T
  $top = [bool]([PmmWin]::GetWindowLong($h, -20) -band 8)
  Write-Output "hwnd=$h title=「$([PmmWin]::Title($h))」 rect=$($r.L),$($r.T),$($r.Ri),$($r.B) size=${w}x${hh} topmost=$top"
  # Zero-sized helper windows (e.g. IME ones) cannot be captured.
  if ($Out -and $w -gt 1 -and $hh -gt 1) {
    $bmp = New-Object System.Drawing.Bitmap $w, $hh
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $hdc = $g.GetHdc()
    [void][PmmCapture]::PrintWindow($h, $hdc, 2)
    $g.ReleaseHdc($hdc); $g.Dispose()
    $bmp.Save("$Out-$i.png"); $bmp.Dispose()
    $i++
  }
}
