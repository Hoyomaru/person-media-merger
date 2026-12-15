# Shared by the tools in this folder (M1 plan A7): start `pmm --check`, find its windows by title,
# send keys, and stop it. Dot-source it: . (Join-Path $PSScriptRoot 'common.ps1')
# Only touches the made-up data under %TEMP%\pmm-m1 and the windows of the pmm process it started.

# Emoji and the supplementary-plane kanji in the results must reach the console as they are.
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public class PmmWin {
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L, T, Ri, B; }
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
  public delegate bool EnumProc(IntPtr h, IntPtr p);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc f, IntPtr p);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr h, int i);
  [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int w, int hh, uint f);
  [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [StructLayout(LayoutKind.Sequential)] public struct KI { public ushort vk, scan; public uint flags, time; public IntPtr extra; }
  [StructLayout(LayoutKind.Explicit, Size = 40)] public struct IN { [FieldOffset(0)] public uint type; [FieldOffset(8)] public KI ki; }
  [DllImport("user32.dll")] public static extern uint SendInput(uint n, IN[] i, int size);
  public static string Title(IntPtr h) { var s = new StringBuilder(512); GetWindowText(h, s, s.Capacity); return s.ToString(); }
  // Visible top-level windows of the given processes (all processes when pids is empty).
  public static List<IntPtr> Find(uint[] pids) {
    var res = new List<IntPtr>();
    EnumWindows((h, p) => { uint wp; GetWindowThreadProcessId(h, out wp);
      if ((pids.Length == 0 || Array.IndexOf(pids, wp) >= 0) && IsWindowVisible(h)) res.Add(h); return true; }, IntPtr.Zero);
    return res;
  }
  static IN Key(ushort vk, ushort scan, uint flags) { var i = new IN(); i.type = 1; i.ki.vk = vk; i.ki.scan = scan; i.ki.flags = flags; return i; }
  public static void Vk(ushort vk) { SendInput(2, new[] { Key(vk, 0, 0), Key(vk, 0, 2) }, Marshal.SizeOf(typeof(IN))); }
  public static void Ctrl(ushort vk) {
    SendInput(4, new[] { Key(0x11, 0, 0), Key(vk, 0, 0), Key(vk, 0, 2), Key(0x11, 0, 2) }, Marshal.SizeOf(typeof(IN)));
  }
  public static void Unicode(string s) {
    foreach (char c in s) SendInput(2, new[] { Key(0, c, 4), Key(0, c, 4 | 2) }, Marshal.SizeOf(typeof(IN)));
  }
}
"@

# The titles `pmm --check` gives its windows (app/pmm-app/src/check.rs).
$PmmMainTitle = 'pmm 確かめ'
$PmmMiniTitle = 'pmm 確かめ（小窓）'

# Where pmm writes the JSON Lines the tools read, unless -Results says otherwise.
$PmmDefaultResults = Join-Path $env:TEMP 'pmm-m1\results'

# Visible windows titled $Title (of process $ProcessId if given), with their rectangle and topmost flag.
function Get-PmmWindow([string]$Title, [int]$ProcessId = 0) {
  $pids = if ($ProcessId) { [uint32[]]@($ProcessId) } else { [uint32[]]@() }
  foreach ($h in [PmmWin]::Find($pids)) {
    if ([PmmWin]::Title($h) -ne $Title) { continue }
    $r = New-Object PmmWin+R; [void][PmmWin]::GetWindowRect($h, [ref]$r)
    [pscustomobject]@{
      H = $h; L = $r.L; T = $r.T; W = $r.Ri - $r.L; Hh = $r.B - $r.T
      Top = [bool]([PmmWin]::GetWindowLong($h, -20) -band 8)
    }
  }
}

# Starts `pmm --check` with $Arguments and waits until its main window is there.
function Start-PmmCheck([string]$Exe, [string[]]$Arguments) {
  $p = Start-Process $Exe -ArgumentList (@('--check') + $Arguments) -PassThru
  for ($i = 0; $i -lt 100; $i++) {
    Start-Sleep -Milliseconds 100
    if (Get-PmmWindow $PmmMainTitle $p.Id) { Start-Sleep -Milliseconds 500; return $p }
  }
  $p.Kill()
  throw "pmm の窓「$PmmMainTitle」が出ませんでした"
}

# Closes the main window (the app quits with it) and waits; kills the process if it does not exit.
function Stop-PmmCheck($Process) {
  $main = Get-PmmWindow $PmmMainTitle $Process.Id | Select-Object -First 1
  if ($main) { [void][PmmWin]::PostMessage($main.H, 0x10, [IntPtr]::Zero, [IntPtr]::Zero) }
  if (-not $Process.WaitForExit(5000)) { '  (閉じなかったので止めました)'; $Process.Kill() }
}

# Brings window $H to the front (an Alt tap lets this process hand the foreground over).
function Set-PmmFront([IntPtr]$H) {
  for ($i = 0; $i -lt 5; $i++) {
    [PmmWin]::Vk(0x12)
    [void][PmmWin]::SetForegroundWindow($H); Start-Sleep -Milliseconds 300
    if ([PmmWin]::GetForegroundWindow() -eq $H) { return $true }
  }
  $false
}
