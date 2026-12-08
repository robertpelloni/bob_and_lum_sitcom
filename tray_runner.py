#!/usr/bin/env python3
"""Desktop System Tray Controller for Bob & Lum Sitcom Dashboard.

Tray menu: Open Dashboard / Start / Stop / Restart / Check Corpus Integrity /
View Log / Quit All (stops dashboard + tray). Dashboard child runs hidden,
BelowNormal, bound to 127.0.0.1, logging to dashboard.log.

Usage: python tray_runner.py [--port 8765] [--headless]
Windows: tray mode by default (DISPLAY is a Unix concept - do not gate on it).
"""
import argparse, json, os, subprocess, sys, threading, time, traceback, urllib.request, webbrowser
from pathlib import Path
REPO_ROOT = Path(__file__).resolve().parent
TRAY_LOG = REPO_ROOT / "tray.log"
TRAY_PIDFILE = REPO_ROOT / "tray.pid"
DASHBOARD_SCRIPT = REPO_ROOT / "dashboard.py"
MANAGE_SCRIPT = REPO_ROOT / "transcribeme" / "manage_corpus.py"
LOG_PATH = REPO_ROOT / "dashboard.log"
DEFAULT_PORT = 8765
dashboard_process = None
server_lock = threading.Lock()

def tray_already_running():
    """A stray second tray shows a second icon and both fight over the menu.
    PID reuse is guarded by checking the process really is tray_runner."""
    try:
        pid = int(TRAY_PIDFILE.read_text().strip())
        out = subprocess.run(["wmic", "process", "where", f"ProcessId={pid}", "get", "CommandLine"],
                             capture_output=True, text=True, timeout=10).stdout
        return "tray_runner" in out
    except Exception:
        return False

def write_pidfile():
    try: TRAY_PIDFILE.write_text(str(os.getpid()), encoding="utf-8")
    except Exception: pass

def dashboard_alive(port):
    try:
        # timeout 2s -> 5s: /api/status can exceed 2s while the server is
        # chewing a corpus scan, and a false "not alive" makes Start spawn a
        # second dashboard onto an occupied port (bind error, exit 2).
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as r:
            return json.loads(r.read().decode()).get("app") == "bob-and-lum-dashboard"
    except Exception:
        return False

def create_tray_image():
    try:
        from PIL import Image, ImageDraw
        img = Image.new("RGBA", (64, 64), color=(0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse([4, 4, 60, 60], fill=(22, 27, 34), outline=(88, 166, 255), width=3)
        d.text((14, 20), "B", fill=(88, 166, 255)); d.text((36, 20), "L", fill=(227, 179, 65))
        return img
    except Exception:
        return None

def start_server(port=DEFAULT_PORT):
    global dashboard_process
    with server_lock:
        if dashboard_process and dashboard_process.poll() is None:
            print(f"Dashboard already running (PID {dashboard_process.pid})"); return
        if dashboard_alive(port):
            print(f"Dashboard already answering on http://127.0.0.1:{port} (external process)"); return
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | 0x00004000  # no window + BELOW_NORMAL
        # open() can throw (locked/removed log, permissions). Falling back to
        # DEVNULL keeps the dashboard alive — a logging problem must not take
        # the service down with it.
        try:
            log = open(LOG_PATH, "a", encoding="utf-8")
        except OSError as e:
            print(f"dashboard.log not writable ({e}); child logs to DEVNULL")
            log = subprocess.DEVNULL
        try:
            dashboard_process = subprocess.Popen([sys.executable, str(DASHBOARD_SCRIPT), "--port", str(port), "--host", "127.0.0.1"],
                cwd=str(REPO_ROOT), stdout=log, stderr=log, creationflags=flags)
        except OSError as e:
            # Popen throws when the interpreter vanished or flags are rejected
            # for this host; the tray must survive and SAY SO rather than die
            # holding the server_lock with no icon and no dashboard.
            print(f"failed to spawn dashboard: {e}")
            dashboard_process = None
            return
        print(f"Started dashboard http://127.0.0.1:{port} (PID {dashboard_process.pid}, BelowNormal, log dashboard.log)")

def stop_server():
    global dashboard_process
    with server_lock:
        if dashboard_process and dashboard_process.poll() is None:
            dashboard_process.terminate()
            try: dashboard_process.wait(timeout=3)
            except subprocess.TimeoutExpired: dashboard_process.kill()
            print("Dashboard stopped."); dashboard_process = None
        else:
            print("Dashboard child not running (external instances are left alone - use Quit on their page).")

def restart_server(port=DEFAULT_PORT):
    stop_server(); time.sleep(0.5); start_server(port)

def run_integrity_check():
    print("Running corpus integrity check (BelowNormal child)...")
    flags = 0x00004000 if os.name == "nt" else 0
    try: subprocess.run([sys.executable, str(MANAGE_SCRIPT), "--check"], cwd=str(REPO_ROOT), creationflags=flags)
    except Exception as e: print(f"check failed: {e}")

def view_log():
    try:
        if os.name == "nt": os.startfile(str(LOG_PATH))  # type: ignore[attr-defined]
        else: subprocess.Popen(["xdg-open", str(LOG_PATH)])
    except Exception: print(f"Log: {LOG_PATH}")

def quit_all(icon=None):
    print("Shutting down Bob & Lum dashboard + tray...")
    stop_server()
    if icon: icon.stop()
    os._exit(0)

def setup_tray(port):
    try:
        import pystray
        from pystray import MenuItem as item
    except ImportError:
        print("pystray not installed. Run: pip install pystray pillow"); return None
    image = create_tray_image()
    if not image:
        print("Pillow not installed / icon failed. Run: pip install pillow"); return None
    def on_status(icon, _):
        alive = dashboard_alive(port)
        state = f"RUNNING on http://127.0.0.1:{port}" if alive else f"STOPPED (nothing answering on :{port})"
        icon.title = f"Bob & Lum Sitcom - dashboard {state}"
        try: icon.notify(f"Dashboard is {state}", "Bob & Lum Sitcom")
        except Exception: print(f"Dashboard status: {state}")
    def open_dashboard(icon_, _):
        # webbrowser.open can throw (no browser registered / shell busy); a
        # menu handler that raises leaves the user clicking into silence.
        try:
            webbrowser.open(f"http://127.0.0.1:{port}")
        except Exception as e:
            print(f"could not open browser: {e} — visit http://127.0.0.1:{port} manually")
    menu = (
        item("Open Sitcom Dashboard", open_dashboard, default=True),
        item("Dashboard Status (check)", on_status),
        item("Start Dashboard Server", lambda i, _: start_server(port)),
        item("Stop Dashboard Server", lambda i, _: stop_server()),
        item("Restart Dashboard Server", lambda i, _: restart_server(port)),
        item("Check Corpus Integrity", lambda i, _: threading.Thread(target=run_integrity_check, daemon=True).start()),
        item("View dashboard.log", lambda i, _: view_log()),
        item("Quit All", lambda i, _: quit_all(i)),
    )
    return pystray.Icon("bob_and_lum", image, f"Bob & Lum Sitcom (:{port})", menu)

def main():
    ap = argparse.ArgumentParser(description="Bob & Lum Sitcom System Tray Controller")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--headless", action="store_true", help="CLI daemon mode, no tray icon")
    ap.add_argument("--status", action="store_true", help="Print dashboard RUNNING/STOPPED for the port and exit (starts nothing)")
    a = ap.parse_args()
    if not a.status and tray_already_running():
        print(f"Tray already running (see {TRAY_PIDFILE}); refusing to start a second icon.")
        return
    if a.status:
        print(f"Dashboard {'RUNNING' if dashboard_alive(a.port) else 'STOPPED'} on http://127.0.0.1:{a.port}")
        return
    start_server(a.port)
    # BUGFIX (v1.5.0): old code required $DISPLAY, which never exists on Windows -> tray never appeared.
    want_tray = not a.headless and (sys.platform == "win32" or bool(os.environ.get("DISPLAY")) or sys.platform == "darwin")
    if not want_tray:
        print("Headless/CLI mode. Ctrl+C to stop.")
        try:
            while True: time.sleep(1)
        except KeyboardInterrupt: quit_all()
    else:
        icon = setup_tray(a.port)
        if icon:
            print(f"System tray icon running (dashboard :{a.port}). Right-click for Open/Start/Stop/Restart/Check/Log/Quit.")
            icon.run()
        else:
            print("Tray init failed; CLI mode. Ctrl+C to stop.")
            try:
                while True: time.sleep(1)
            except KeyboardInterrupt: quit_all()
if __name__ == "__main__":
    write_pidfile()
    try:
        main()
    except BaseException:
        # A tray that dies leaves a GHOST icon that Windows only culls on hover
        # (owner window no longer responds) — the exact "disappeared when I
        # hovered" symptom. Record why it died so the next report is evidence.
        try:
            with open(TRAY_LOG, "a", encoding="utf-8") as f:
                f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] tray_runner FATAL, pid {os.getpid()}\n")
                traceback.print_exc(file=f)
        except Exception:
            pass
        raise
