# Capture each visible top-level window of a process with PrintWindow, even
# when covered by other windows. Prints rect and topmost flag per window.
# Usage: powershell -NoProfile -File scripts\capture-window.ps1 m0-gpui <out prefix>
# Writes <out prefix>-0.png, -1.png, ... (omit the prefix to only list windows).
param([string]$Name, [string]$Out)
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public class CW {
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L, T, Ri, B; }
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
  public delegate bool EnumProc(IntPtr h, IntPtr p);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc f, IntPtr p);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr h, IntPtr hdc, uint f);
  [DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr h, int i);
  public static List<IntPtr> Find(uint[] pids) {
    var res = new List<IntPtr>();
    EnumWindows((h, p) => {
      uint wp; GetWindowThreadProcessId(h, out wp);
      if (Array.IndexOf(pids, wp) >= 0 && IsWindowVisible(h)) res.Add(h);
      return true; }, IntPtr.Zero);
    return res;
  }
}
"@
$pids = [uint32[]]@((Get-Process $Name).Id)
$i = 0
foreach ($h in [CW]::Find($pids)) {
  $r = New-Object CW+R; [void][CW]::GetWindowRect($h, [ref]$r)
  $w = $r.Ri - $r.L; $hh = $r.B - $r.T
  $ex = [CW]::GetWindowLong($h, -20)
  Write-Output "hwnd=$h rect=$($r.L),$($r.T),$($r.Ri),$($r.B) size=${w}x${hh} topmost=$([bool]($ex -band 8))"
  # Zero-sized helper windows (e.g. IME ones) cannot be captured.
  if ($Out -and $w -gt 1 -and $hh -gt 1) {
    $bmp = New-Object System.Drawing.Bitmap $w, $hh
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $hdc = $g.GetHdc()
    [void][CW]::PrintWindow($h, $hdc, 2)
    $g.ReleaseHdc($hdc); $g.Dispose()
    $bmp.Save("$Out-$i.png"); $bmp.Dispose()
    $i++
  }
}
