# start_tray_hidden.ps1 - console-independent tray launch (no popup, BelowNormal, single-instance)
# Why this exists: a tray started from a terminal DIES when that terminal closes,
# leaving a ghost icon that Windows only removes when you hover it ("the icon
# disappeared when I hovered!"). pythonw + detached start means no console owns
# the tray's lifetime.
$ErrorActionPreference = 'SilentlyContinue'
$repo = 'C:\Users\hyper\workspace\bob_and_lum_sitcom'
$trayLog = Join-Path $repo 'tray.log'
$pidfile = Join-Path $repo 'tray.pid'
# BUGFIX (v1.7.9): if the environment carries BOTH 'Home' and 'HOME' (Git Bash /
# Cygwin parents do this), Start-Process throws "Key in dictionary: 'Home'" and
# the launcher dies silently. Drop the duplicate case before spawning.
if ($env:Home -and $env:HOME) { Remove-Item Env:HOME -ErrorAction SilentlyContinue }
# Single-instance: refuse if the pidfile's process is really our tray_runner.
if (Test-Path $pidfile) {
  $oldPid = 0
  try { $oldPid = [int](Get-Content $pidfile -Raw).Trim() } catch {}
  if ($oldPid -gt 0) {
    $cl = (Get-CimInstance Win32_Process -Filter "ProcessId=$oldPid").CommandLine
    if ($cl -like '*tray_runner*') { exit 0 }  # already running - leave it alone
  }
}
$pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pyw) { $pyw = (Get-Command python.exe -ErrorAction SilentlyContinue).Source }
if (-not $pyw) { exit 1 }
$p = Start-Process -FilePath $pyw -ArgumentList @("$repo\tray_runner.py", '--port', '8765') `
     -WorkingDirectory $repo -WindowStyle Hidden -RedirectStandardOutput $trayLog -RedirectStandardError "$trayLog.err" -PassThru
if (-not $p) { 'start_tray_hidden: Start-Process failed' | Out-File "$trayLog.err" -Append; exit 3 }
try { $p.PriorityClass = 'BelowNormal' } catch {}
exit 0
