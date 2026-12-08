# start_edge_cdp.ps1 - one-click recovery for a dead CDP port on Edge :9222
# ROOT CAUSE (2026-12-08): Chrome 136+ (Edge inherits it) SILENTLY IGNORES
# --remote-debugging-port when the browser runs on the DEFAULT user data dir
# UNLESS --user-data-dir is passed EXPLICITLY. Edge's auto-update relaunch
# (observed 04:14, command line kept the port flag + --restore-last-session but
# dropped --user-data-dir) therefore never binds the debug socket. Verified the
# flag itself still works in this build (158.0.4370.61): a throwaway profile on
# :9223 bound in 3 seconds. The fix is a full relaunch WITH the explicit switch.
# NOTE: this quits Edge; tabs come back via --restore-last-session. Run it when
# no downloads/generations are in flight. Idempotent if 9222 already listens.
$ErrorActionPreference = 'SilentlyContinue'
$edge = 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
$udd  = 'C:\Users\hyper\AppData\Local\Microsoft\Edge\User Data'
function cdp_up { (Test-NetConnection 127.0.0.1 -Port 9222 -InformationLevel Quiet -WarningAction SilentlyContinue) }
if (cdp_up) { 'start_edge_cdp: CDP already listening on 9222 - nothing to do'; exit 0 }
Stop-Process -Name msedge -Force   # tabs restore below; no profile reset
Start-Sleep -Seconds 3
Start-Process -FilePath $edge -ArgumentList @(
  '--remote-debugging-port=9222',
  ('--user-data-dir="' + $udd + '"'),
  '--restore-last-session'
)
Start-Sleep -Seconds 6
if (cdp_up) { 'start_edge_cdp: OK - CDP listening on 9222'; exit 0 }
'start_edge_cdp: FAILED - port still not bound (check for a stray msedge holding the singleton)'
exit 1
