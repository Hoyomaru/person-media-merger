# T4 check: rename a tree row with the Microsoft IME, typing real keys, and read what the
# input received from %TEMP%\pmm-m0\results\ime.jsonl.
# Usage: pwsh -NoProfile -File scripts\t4-ime.ps1 <path to m0-gpui.exe or m0-egui.exe> [screenshot prefix]
# Keys are sent only while the spike's window is in front. Renames only the fake tree.
param([string]$Exe, [string]$Shots)
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class T4 {
  [StructLayout(LayoutKind.Sequential)] public struct KI { public ushort vk, scan; public uint flags, time; public IntPtr extra; }
  [StructLayout(LayoutKind.Explicit, Size = 40)] public struct IN { [FieldOffset(0)] public uint type; [FieldOffset(8)] public KI ki; }
  [DllImport("user32.dll")] public static extern uint SendInput(uint n, IN[] i, int size);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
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
$log = Join-Path $env:TEMP 'pmm-m0\results\ime.jsonl'
$start = @(Get-Content $log -ErrorAction SilentlyContinue).Count
$app = Start-Process $Exe -ArgumentList '--mini', 'none' -PassThru
Start-Sleep -Seconds 4
$h = [T4]::Biggest([uint32]$app.Id)

function Front {
  for ($i = 0; $i -lt 5; $i++) {
    [T4]::Vk(0x12)  # Alt tap: lets this process hand the foreground over
    [void][T4]::SetForegroundWindow($h); Start-Sleep -Milliseconds 300
    if ([T4]::GetForegroundWindow() -eq $h) { return }
  }
  throw 'the spike window did not come to the front'
}
function Keys([string]$Label, [object[]]$Seq) {
  if ([T4]::GetForegroundWindow() -ne $h) { Front }
  foreach ($k in $Seq) {
    if ($k -is [string]) { [T4]::Unicode($k) } else { [T4]::Vk([uint16]$k) }
    Start-Sleep -Milliseconds 120
  }
  Start-Sleep -Milliseconds 500
  Write-Host "  sent: $Label"
}
function Shot([string]$Name) {
  if ($Shots) { & (Join-Path $PSScriptRoot 'capture-window.ps1') $app.ProcessName "$Shots-$Name" | ForEach-Object { Write-Host "    $Name $_" } }
}
$IME_ON = 0x16; $IME_OFF = 0x1A; $F2 = 0x71; $ENTER = 0x0D; $ESC = 0x1B; $SPACE = 0x20; $BACK = 0x08; $LEFT = 0x25
function Letters([string]$s) { @($s.ToUpper().ToCharArray() | ForEach-Object { [int]$_ }) }

try {
  Front
  Keys 'IME off, T (tree tab)' @($IME_OFF, 0x54)
  Keys 'F2 (rename the root row)' @($F2)
  Keys 'IME on, n i h o n' (@($IME_ON) + (Letters 'nihon'))
  Shot 'composing'
  Keys 'Space (convert)' @($SPACE)
  Shot 'converted'
  Keys 'Enter (commit the conversion; must not rename yet)' @($ENTER)
  Keys 'Enter (rename)' @($ENTER)
  Keys 'F2, k a' (@($F2) + (Letters 'ka'))
  Keys 'Esc (drop the composition)' @($ESC)
  Keys 'Esc (cancel the rename)' @($ESC)
  Keys 'IME off, F2, emoji / supplementary kanji / dakuten / ZWJ family' @($IME_OFF, $F2, "😀$([char]::ConvertFromUtf32(0x20BB7))か$([char]0x3099)👨$([char]0x200D)👩$([char]0x200D)👧")
  Keys 'Backspace (the whole family emoji)' @($BACK)
  Keys 'Left (over か + dakuten as one)' @($LEFT)
  Keys 'Backspace (the supplementary kanji)' @($BACK)
  Shot 'unicode'
  Keys 'Enter (rename)' @($ENTER)
  # Same characters again, pasted instead of typed (the clipboard text is put back afterwards).
  $saved = Get-Clipboard -Raw
  try {
    Set-Clipboard -Value "😀$([char]::ConvertFromUtf32(0x20BB7))か$([char]0x3099)👨$([char]0x200D)👩$([char]0x200D)👧"
    Keys 'F2, Ctrl+V (paste the same characters)' @($F2)
    [T4]::Ctrl(0x56); Start-Sleep -Milliseconds 500
    Keys 'Backspace, Left, Backspace (as above)' @($BACK, $LEFT, $BACK)
    Keys 'Enter (rename)' @($ENTER)
  } finally {
    if ($null -ne $saved) { Set-Clipboard -Value $saved } else { Set-Clipboard -Value $null }
  }
} finally {
  [void][T4]::PostMessage($h, 0x10, [IntPtr]::Zero, [IntPtr]::Zero)
  [void]$app.WaitForExit(5000)
}
"--- ime.jsonl (new lines) ---"
Get-Content $log -Encoding utf8 | Select-Object -Skip $start | ForEach-Object {
  $j = $_ | ConvertFrom-Json
  if ($j.event -eq 'tree') { "tree: $($j.status) / name=$($j.name)" }
  else { "{0,-14} text=「{1}」 marked={2} cursor16={3}" -f $j.event, $j.text, $(if ($null -ne $j.marked) { "「$($j.marked)」" } else { '-' }), $j.cursor16 }
}
