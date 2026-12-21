# Places the demo windows so they tile the screen: the scoreboard on the left, Telegram top right,
# the narration terminal bottom right. Sizes are fractions of the primary screen, so it works at any
# resolution and scaling. Called by demo/record.sh:
#
#   layout.ps1 -Snapshot FILE -Save   before opening the narration terminal: remember the terminal windows open now
#   layout.ps1 -Snapshot FILE         place the windows; the terminal is the one that wasn't in FILE
#   layout.ps1 -List                  show the candidate windows
#
# Windows are matched exactly, so other windows (like the terminal you run this from) never move.
param(
  [string]$Snapshot = "",
  [switch]$Save,
  [switch]$List,
  [double]$Split = 0.6,           # share of the width for the scoreboard
  [double]$TelegramShare = 0.62   # share of the right column's height for Telegram
)
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Text;
using System.Text.RegularExpressions;
using System.Runtime.InteropServices;
public class Win {
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc f, IntPtr l);
  [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
  [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int w, int h2, uint flags);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);

  // "handle<TAB>title" for each visible, titled top-level window of these processes.
  public static string[] Windows(int[] pids) {
    var o = new System.Collections.Generic.List<string>();
    EnumWindows((h, l) => {
      var sb = new StringBuilder(512);
      GetWindowText(h, sb, 512);
      uint pid; GetWindowThreadProcessId(h, out pid);
      if (IsWindowVisible(h) && sb.Length > 0 && Array.IndexOf(pids, (int)pid) >= 0) o.Add(h.ToInt64() + "\t" + sb);
      return true;
    }, IntPtr.Zero);
    return o.ToArray();
  }

  // The first such window whose whole title matches the regex and whose handle isn't in skip.
  public static IntPtr Find(int[] pids, string pattern, long[] skip) {
    var re = new Regex(pattern);
    foreach (var w in Windows(pids)) {
      var parts = w.Split(new[] { '\t' }, 2);
      long h = long.Parse(parts[0]);
      if (re.IsMatch(parts[1]) && Array.IndexOf(skip, h) < 0) return new IntPtr(h);
    }
    return IntPtr.Zero;
  }
}
"@

function Pids([string]$process) {
  return [int[]]@(Get-Process -Name $process -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
}

function Terminal-Handles {
  $ids = Pids "WindowsTerminal"
  if (-not $ids.Count) { return [long[]]@() }
  return [long[]]@([Win]::Windows($ids) | ForEach-Object { [long]($_ -split "`t")[0] })
}

function Place([string]$name, [string]$process, [string]$pattern, [int]$x, [int]$y, [int]$w, [int]$h, [long[]]$skip = @()) {
  for ($i = 0; $i -lt 40; $i++) {
    $ids = Pids $process
    if ($ids.Count) {
      $win = [Win]::Find($ids, $pattern, $skip)
      if ($win -ne [IntPtr]::Zero) {
        [void][Win]::ShowWindow($win, 9)                                           # SW_RESTORE
        [void][Win]::SetWindowPos($win, [IntPtr]::Zero, $x, $y, $w, $h, 0x0040)    # SWP_SHOWWINDOW
        [void][Win]::SetForegroundWindow($win)
        Write-Output "placed $name at $x,$y ${w}x$h"
        return
      }
    }
    Start-Sleep -Milliseconds 250
  }
  Write-Output "NOT FOUND: $name"
}

if ($List) {
  foreach ($p in "chrome", "Telegram", "WindowsTerminal") {
    $ids = Pids $p
    if ($ids.Count) { Write-Output "--- $p"; [Win]::Windows($ids) | ForEach-Object { Write-Output "  $_" } }
  }
  return
}
if ($Save) {
  (Terminal-Handles) -join "`n" | Set-Content -Path $Snapshot
  return
}

$s = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$left = [int]($s.Width * $Split)
$tgH = [int]($s.Height * $TelegramShare)
# The scoreboard app window is titled "Devon" or "(2) Devon"; browser tabs end in "- Google Chrome".
Place "scoreboard" "chrome" '^(\(\d+\) )?Devon$' 0 0 $left $s.Height
Place "telegram" "Telegram" '.' $left 0 ($s.Width - $left) $tgH
# The narration terminal is the Windows Terminal window that wasn't open at the snapshot (WSL sets
# terminal titles to the running command, so the title can't identify it). No snapshot: it stays put.
if ($Snapshot -and (Test-Path $Snapshot)) {
  [long[]]$before = @(Get-Content $Snapshot | Where-Object { $_.Trim() } | ForEach-Object { [long]$_ })
  Place "terminal" "WindowsTerminal" '.' $left $tgH ($s.Width - $left) ($s.Height - $tgH) $before
}
