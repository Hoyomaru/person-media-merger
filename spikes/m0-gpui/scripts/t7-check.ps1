# T7 check: the fake worker runs as a child, dies with the app (closed or killed),
# and a crash of the worker is recorded.
# Usage: pwsh -NoProfile -File scripts\t7-check.ps1 <path to m0-gpui.exe>
# Only starts the spike and spikes\fake-worker; writes nothing but %TEMP%\pmm-m0\results.
param([string]$Exe)
Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public class T7 {
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L, T, Ri, B; }
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
  public delegate bool EnumProc(IntPtr h, IntPtr p);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc f, IntPtr p);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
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
$results = Join-Path $env:TEMP 'pmm-m0\results'

function Get-Descendants([int]$RootId) {
  $all = Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId, Name
  $found = @(); $queue = @($RootId)
  while ($queue.Count -gt 0) {
    $id = $queue[0]; $queue = @($queue | Select-Object -Skip 1)
    foreach ($c in $all | Where-Object { $_.ParentProcessId -eq $id }) { $found += $c; $queue += [int]$c.ProcessId }
  }
  $found
}
function Test-Alive([int[]]$Ids) { @($Ids | Where-Object { Get-Process -Id $_ -ErrorAction SilentlyContinue }).Count }
function Start-App([string]$Mode) {
  $p = Start-Process $Exe -ArgumentList '--worker', $Mode, '--mini', 'none' -PassThru
  Start-Sleep -Seconds 4
  $kids = @(Get-Descendants $p.Id)
  Write-Host "  app pid $($p.Id); children: $(($kids | ForEach-Object { "$($_.Name)#$($_.ProcessId)" }) -join ', ')"
  [pscustomobject]@{ P = $p; Kids = [int[]]@($kids | ForEach-Object { [int]$_.ProcessId }) }
}

"1) close the main window -> worker must stop"
$a = Start-App 'slow'
[void][T7]::PostMessage([T7]::Biggest([uint32]$a.P.Id), 0x10, [IntPtr]::Zero, [IntPtr]::Zero)
$exited = $a.P.WaitForExit(5000)
Start-Sleep -Milliseconds 500
"  app exited: $exited; children still alive: $(Test-Alive $a.Kids)"

"2) kill the app (taskkill /F) -> worker must stop"
$a = Start-App 'flood'
Stop-Process -Id $a.P.Id -Force
[void]$a.P.WaitForExit(5000)
Start-Sleep -Milliseconds 500
"  children still alive: $(Test-Alive $a.Kids)"

"3) worker crashes after 15 lines -> recorded"
$before = @(Get-Content (Join-Path $results 'worker.jsonl') -ErrorAction SilentlyContinue).Count
$a = Start-App 'crash'
Start-Sleep -Seconds 2
$lines = @(Get-Content (Join-Path $results 'worker.jsonl') -Encoding utf8 -ErrorAction SilentlyContinue)
"  new worker.jsonl lines: $(($lines | Select-Object -Skip $before) -join ' | ')"
"  app still running after worker crash: $(-not $a.P.HasExited)"
[void][T7]::PostMessage([T7]::Biggest([uint32]$a.P.Id), 0x10, [IntPtr]::Zero, [IntPtr]::Zero)
[void]$a.P.WaitForExit(5000)
