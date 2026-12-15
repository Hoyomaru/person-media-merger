# T1 check: the mini window is topmost, its bounds are saved and restored,
# and an off-screen saved position is moved back onto the primary monitor.
# Usage: powershell -NoProfile -File scripts\t1-check.ps1 <path to m0-gpui.exe> [state file name]
# The egui spike (T8) keeps its state in window-egui.json: pass that as the second argument.
# Only touches %TEMP%\pmm-m0\<state file name>.
param([string]$Exe, [string]$State = 'window.json')
Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public class T1 {
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L, T, Ri, B; }
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
  public delegate bool EnumProc(IntPtr h, IntPtr p);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc f, IntPtr p);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr h, int i);
  [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int w, int hh, uint f);
  [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  public static List<IntPtr> Find(uint pid) {
    var res = new List<IntPtr>();
    EnumWindows((h, p) => { uint wp; GetWindowThreadProcessId(h, out wp);
      if (wp == pid && IsWindowVisible(h)) res.Add(h); return true; }, IntPtr.Zero);
    return res;
  }
}
"@
$json = Join-Path $env:TEMP "pmm-m0\$State"
function Get-Windows($proc) {
  $out = @()
  foreach ($h in [T1]::Find([uint32]$proc.Id)) {
    $r = New-Object T1+R; [void][T1]::GetWindowRect($h, [ref]$r)
    $out += [pscustomobject]@{ H = $h; L = $r.L; T = $r.T; W = $r.Ri - $r.L; Hh = $r.B - $r.T; Top = [bool]([T1]::GetWindowLong($h, -20) -band 8) }
  }
  $out
}
function Start-App { $p = Start-Process $Exe -PassThru; Start-Sleep -Seconds 3; $p }
function Stop-App($p) {
  $main = Get-Windows $p | Sort-Object W -Descending | Select-Object -First 1
  [void][T1]::PostMessage($main.H, 0x10, [IntPtr]::Zero, [IntPtr]::Zero)
  if (-not $p.WaitForExit(5000)) { "  (did not exit on WM_CLOSE; killing)"; $p.Kill() } else { "  exited on main WM_CLOSE" }
}

Remove-Item $json -ErrorAction SilentlyContinue
"1) first start (no saved state)"
$p = Start-App
$mini = Get-Windows $p | Where-Object { $_.W -gt 50 } | Sort-Object W | Select-Object -First 1
"  mini: $($mini.L),$($mini.T) $($mini.W)x$($mini.Hh) topmost=$($mini.Top)"
"2) move mini to 500,300 size 250x420 (as if dragged)"
[void][T1]::SetWindowPos($mini.H, [IntPtr]::Zero, 500, 300, 250, 420, 0x0014)  # NOZORDER|NOACTIVATE
Start-Sleep -Milliseconds 800
"  saved: $(Get-Content $json -ErrorAction SilentlyContinue)"
Stop-App $p
"3) restart: position should come back"
$p = Start-App
$mini = Get-Windows $p | Where-Object { $_.W -gt 50 } | Sort-Object W | Select-Object -First 1
"  mini: $($mini.L),$($mini.T) $($mini.W)x$($mini.Hh) topmost=$($mini.Top)"
Stop-App $p
"4) saved position off every monitor -> should move on screen"
'{"left":20000,"top":20000,"right":20250,"bottom":20420}' | Set-Content $json
$p = Start-App
$mini = Get-Windows $p | Where-Object { $_.W -gt 50 } | Sort-Object W | Select-Object -First 1
"  mini: $($mini.L),$($mini.T) $($mini.W)x$($mini.Hh) topmost=$($mini.Top)"
Stop-App $p
