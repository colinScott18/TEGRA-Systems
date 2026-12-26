#!/usr/bin/env python3
"""
Ultrasonic humidifier on/off switch: GPIO23 -> MOSFET -> humidifier
===================================================================

No third-party Python packages: uses the `pinctrl` command that ships with
Raspberry Pi OS (falls back to `raspi-gpio` on older images).

Usage
-----
  python3 humidifier.py on            switch on and leave it on (script exits)
  python3 humidifier.py off           switch off
  python3 humidifier.py on 30         switch on for 30 seconds, then off automatically
  python3 humidifier.py status        show whether it is on
  python3 humidifier.py               interactive prompt (on / off / on <seconds> / status / quit)

(If you get a permission error, run it with sudo.)

Safety behaviour
----------------
  * Interactive mode switches the humidifier OFF when you quit, press Ctrl-C or
    the script is terminated, so closing the terminal doesn't leave it running.
  * A timed run (`on 30`) switches it off at the end, on Ctrl-C and on SIGTERM.
  * A one-shot `on` with no time deliberately leaves it on, because the script
    has to exit. Use `off` later, or use a timed run.
  * MAX_ON_SECONDS caps any timed run.
  * If the Pi crashes or the script is killed hard, the pin keeps its last level.
    After a reboot the pin is an undriven input, so add a 10 kohm pull-down
    resistor from the MOSFET gate (GPIO23 side) to GND so the humidifier stays
    off until the script switches it on.

Hardware note
-------------
  Use a logic-level MOSFET (it must switch fully on from 3.3 V). If your MOSFET
  board turns the load on when the input is LOW, set ACTIVE_HIGH = False.
"""

import atexit
import re
import shutil
import signal
import subprocess
import sys
import time

# ============================================================================
# CONFIGURATION
# ============================================================================
HUMIDIFIER_PIN = 23          # BCM GPIO number
ACTIVE_HIGH = True           # True: pin HIGH = humidifier ON
MAX_ON_SECONDS = 3600        # longest allowed timed run
# ============================================================================

TOOL = shutil.which("pinctrl") or shutil.which("raspi-gpio")


def _run(*args: str) -> str:
    if not TOOL:
        raise RuntimeError("Neither 'pinctrl' nor 'raspi-gpio' was found on this system.")
    res = subprocess.run([TOOL, *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"{TOOL} {' '.join(args)} failed: {res.stderr.strip() or 'try sudo'}")
    return res.stdout


def set_humidifier(on: bool) -> None:
    high = on if ACTIVE_HIGH else not on
    _run("set", str(HUMIDIFIER_PIN), "op", "dh" if high else "dl")


def is_on() -> bool:
    out = _run("get", str(HUMIDIFIER_PIN))
    if re.search(r"\bip\b|func=INPUT", out):          # not driven as an output
        return False
    m = re.search(r"\|\s*(hi|lo)\b", out) or re.search(r"level=([01])", out)
    if not m:
        raise RuntimeError(f"Could not read GPIO{HUMIDIFIER_PIN}: {out.strip()}")
    level_high = m.group(1) in ("hi", "1")
    return level_high if ACTIVE_HIGH else not level_high


def status_text() -> str:
    return f"Humidifier (GPIO{HUMIDIFIER_PIN}): {'ON' if is_on() else 'off'}"


def _off_quietly() -> None:
    try:
        set_humidifier(False)
    except Exception as exc:
        print(f"WARNING: could not switch the humidifier off: {exc}", file=sys.stderr)


def run_timed(seconds: float) -> None:
    """Switch on, wait, switch off. Always switches off afterwards."""
    if seconds <= 0:
        raise ValueError("Seconds must be a positive number")
    if seconds > MAX_ON_SECONDS:
        print(f"{seconds:.0f} s exceeds the limit, using {MAX_ON_SECONDS} s.")
        seconds = MAX_ON_SECONDS
    set_humidifier(True)
    print(f"Humidifier ON for {seconds:.0f} s (Ctrl-C to stop early)")
    try:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(min(0.5, max(0.0, end - time.monotonic())))
    finally:
        set_humidifier(False)
        print("Humidifier off")


def parse_seconds(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        raise ValueError(f"'{text}' is not a number of seconds")


def _sigterm(_signum, _frame):
    raise SystemExit(0)


HELP = """Commands:
  on             switch on (stays on until you say off or quit)
  on <seconds>   switch on, then off automatically
  off            switch off
  status
  help / quit    (quitting switches the humidifier off)"""


def interactive() -> int:
    atexit.register(_off_quietly)
    signal.signal(signal.SIGTERM, _sigterm)
    print(HELP)
    print(status_text())
    try:
        while True:
            try:
                line = input("humidifier> ").strip().lower()
            except EOFError:
                break
            if not line:
                continue
            parts = line.split()
            cmd = parts[0]
            try:
                if cmd in ("quit", "exit", "q"):
                    break
                elif cmd == "help":
                    print(HELP)
                elif cmd == "status":
                    print(status_text())
                elif cmd == "off" and len(parts) == 1:
                    set_humidifier(False)
                    print(status_text())
                elif cmd == "on" and len(parts) == 1:
                    set_humidifier(True)
                    print(status_text())
                elif cmd == "on" and len(parts) == 2:
                    run_timed(parse_seconds(parts[1]))
                else:
                    print("Unrecognised command. Type 'help'.")
            except (ValueError, RuntimeError) as exc:
                print(f"Error: {exc}")
            except KeyboardInterrupt:
                print()                              # timed run cancelled; already switched off
    except KeyboardInterrupt:
        print()
    finally:
        _off_quietly()
        print("Humidifier off.")
    return 0


def main() -> int:
    args = [a.lower() for a in sys.argv[1:]]
    try:
        if not args:
            return interactive()
        signal.signal(signal.SIGTERM, _sigterm)
        cmd = args[0]
        if cmd == "status" and len(args) == 1:
            print(status_text())
        elif cmd == "off" and len(args) == 1:
            set_humidifier(False)
            print(status_text())
        elif cmd == "on" and len(args) == 1:
            set_humidifier(True)
            print(status_text())
            print("It will stay on until you run: python3 humidifier.py off")
        elif cmd == "on" and len(args) == 2:
            run_timed(parse_seconds(args[1]))
        else:
            print(__doc__.split("Safety behaviour")[0])
            return 1
    except (ValueError, RuntimeError) as exc:
        print(f"Error: {exc}")
        return 1
    except KeyboardInterrupt:
        print()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
