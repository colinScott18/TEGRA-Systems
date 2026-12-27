#!/usr/bin/env python3
"""TEGRA Reactor - start the control engine, the web server and the dashboard.

    python run.py                 # auto-detect hardware, open full screen
    python run.py --sim           # force the simulation backend
    python run.py --pi            # force the Raspberry Pi backend
    python run.py --no-browser    # headless (service / SSH)
    python run.py --port 8800 --host 0.0.0.0
    python run.py --windowed      # normal browser window instead of kiosk
    python run.py --off           # force every output off and exit

On a Raspberry Pi the dashboard opens in Chromium's kiosk mode; on Windows in
Chrome or Edge app mode, started full screen.  Ctrl-C shuts the engine down and
drives every output off.
"""

import argparse
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import time
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tegra import paths                                       # noqa: E402
from tegra.config import ConfigStore                          # noqa: E402
from tegra.engine import Engine                                # noqa: E402
from tegra.server import build_server, serve_forever           # noqa: E402

BROWSER_PROCESS = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TEGRA Reactor control dashboard")
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument("--sim", action="store_true", help="force the simulation backend")
    backend.add_argument("--pi", action="store_true", help="force the Raspberry Pi backend")
    parser.add_argument("--host", default=None, help="bind address (default from config)")
    parser.add_argument("--port", type=int, default=None, help="TCP port (default from config)")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser")
    parser.add_argument("--windowed", action="store_true",
                        help="open a normal window instead of full screen / kiosk")
    parser.add_argument("--off", action="store_true",
                        help="drive every output off and exit (use after a crash)")
    return parser.parse_args()


def find_browser():
    """Return (executable, kiosk_flags, window_flags) for this platform."""
    if platform.system() == "Windows":
        candidates = [
            os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
            os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        ]
    else:
        candidates = [shutil.which(name) for name in
                      ("chromium-browser", "chromium", "google-chrome",
                       "google-chrome-stable", "firefox")]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def open_dashboard(url: str, kiosk: bool) -> None:
    global BROWSER_PROCESS
    browser = find_browser()
    if not browser:
        webbrowser.open(url)
        print("  Opened the default browser. Press F11 for full screen.")
        return

    profile = os.path.join(paths.DATA_DIR, "browser-profile")
    args = [browser]
    if "firefox" in os.path.basename(browser).lower():
        args += ["--kiosk" if kiosk else "--new-window", url]
    else:
        args += [
            f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check",
            "--disable-session-crashed-bubble", "--disable-infobars",
            "--autoplay-policy=no-user-gesture-required",
            "--password-store=basic",
        ]
        if kiosk:
            args += ["--kiosk", "--start-fullscreen", "--start-maximized", url]
        else:
            args += [f"--app={url}", "--start-maximized"]
    try:
        BROWSER_PROCESS = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"  Dashboard opened {'full screen' if kiosk else 'in a window'} "
              f"({os.path.basename(browser)}).")
    except OSError as exc:
        print(f"  Could not start {browser}: {exc}; falling back to the default browser.")
        webbrowser.open(url)


def wait_for_server(host: str, port: int, timeout: float = 5.0) -> bool:
    target = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((target, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def main() -> int:
    args = parse_args()
    paths.ensure_dirs()
    config = ConfigStore()

    force = "sim" if args.sim else "pi" if args.pi else None

    if args.off:
        engine = Engine(config, force_backend=force)
        engine.all_off("command line --off")
        engine.stop()
        print("Every output has been driven off.")
        return 0

    host = args.host or config.get("server.host", "127.0.0.1")
    port = int(args.port or config.get("server.port", 8800))

    engine = Engine(config, force_backend=force)
    engine.start()

    stopping = {"flag": False, "reason": None}

    def request_exit(reason: str = "operator exit") -> None:
        """Called by the dashboard's Exit button (after its confirmation)."""
        stopping["reason"] = reason
        stopping["flag"] = True

    try:
        httpd = build_server(engine, config, host, port, shutdown=request_exit)
    except OSError as exc:
        engine.stop()
        print(f"Could not bind {host}:{port} — {exc}\n"
              f"Another copy may already be running; try --port 8801.")
        return 1
    serve_forever(httpd)

    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{display_host}:{port}/"

    print("=" * 66)
    print(f"  TEGRA Reactor control — {engine.backend.name}"
          f"{'  [SIMULATED HARDWARE]' if engine.backend.simulated else ''}")
    print(f"  Dashboard:  {url}")
    print(f"  Data:       {paths.DATA_DIR}")
    print(f"  Platform:   {platform.system()} {platform.release()} · Python "
          f"{platform.python_version()}")
    print("  Ctrl-C to shut down (every output is driven off on exit).")
    print("=" * 66)

    # The Controllers scripts simply require root for /sys/class/pwm and
    # pinctrl.  Refusing to start would take the sensors and logging down with
    # the Peltier, so say it plainly instead and keep everything else running.
    pwm = engine.backend.health().get("peltier_pwm") or {}
    if not pwm.get("ok"):
        as_root = hasattr(os, "geteuid") and os.geteuid() == 0
        print()
        print("  !! The Peltier's hardware PWM is not usable:")
        print(f"     {pwm.get('error', 'unavailable')}")
        if not as_root:
            print("     Run as root, exactly as the Controllers scripts do:")
            print("         sudo python3 run.py")
        print("     Everything else — sensors, logging, pumps, fans, light —"
              " keeps working.")
        print()

    # Same reasoning for the I2C sensors: a missing library is nearly always
    # the wrong interpreter, and that is worth saying at the console rather
    # than leaving it to be discovered on the status page.
    health = engine.backend.health()
    missing = [name for name in ("sht40", "bmp388")
               if not (health.get(name) or {}).get("ok")]
    if missing and not engine.backend.simulated:
        detail = (health.get(missing[0]) or {}).get("error") or "unavailable"
        print()
        print(f"  !! {' and '.join(missing).upper()} unavailable:")
        for line in textwrap.wrap(detail, 70):
            print(f"     {line}")
        print("     The reactor still runs; those readings will be blank.")
        print()

    open_browser = not args.no_browser and config.get("server.open_browser", True)
    if open_browser and wait_for_server(host, port):
        kiosk = not args.windowed and bool(config.get("ui.fullscreen", True))
        open_dashboard(url, kiosk)

    done = {"flag": False}

    def shutdown(_signum=None, _frame=None):
        if done["flag"]:
            return
        done["flag"] = True
        stopping["flag"] = True
        print(f"\nShutting down ({stopping['reason'] or 'console'}): "
              "driving every output off…")
        try:
            httpd.shutdown()
        except Exception:                                      # noqa: BLE001
            pass
        engine.stop()
        if BROWSER_PROCESS and BROWSER_PROCESS.poll() is None:
            try:
                BROWSER_PROCESS.terminate()
            except Exception:                                  # noqa: BLE001
                pass
        print("Stopped.")

    signal.signal(signal.SIGINT, shutdown)
    try:
        signal.signal(signal.SIGTERM, shutdown)
    except (AttributeError, ValueError):
        pass

    try:
        while not stopping["flag"]:
            time.sleep(0.2)
            if BROWSER_PROCESS and BROWSER_PROCESS.poll() is not None and open_browser:
                # The operator closed the dashboard window: keep the reactor
                # running headless rather than killing the control loop.
                globals()["BROWSER_PROCESS"] = None
                print("  Dashboard window closed; the reactor keeps running. "
                      f"Reopen it at {url}")
    except KeyboardInterrupt:
        pass
    shutdown()                       # also covers Exit from the dashboard
    return 0


if __name__ == "__main__":
    sys.exit(main())
