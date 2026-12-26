#!/usr/bin/env python3
"""
On/off control for two fans on plain GPIO pins
==============================================

  GPIO24 -> Peltier cooling fan
  GPIO25 -> Oxygen replenishing fan

No third-party Python packages: uses the `pinctrl` command that ships with
Raspberry Pi OS (falls back to `raspi-gpio` on older images).

IMPORTANT (hardware): a GPIO pin can only supply a few mA. Each pin must drive
a MOSFET driver board, transistor or relay module that switches the fan, never
the fan directly. If your switching board turns the fan on when the input is
LOW, set ACTIVE_HIGH = False for that fan below.

Usage
-----
  python3 gpio_fans.py                       interactive prompt
  python3 gpio_fans.py peltier on            one-shot commands
  python3 gpio_fans.py oxygen off
  python3 gpio_fans.py all on
  python3 gpio_fans.py status

(If you get a permission error, run it with sudo.)

The pins keep their last state after this script exits, so a fan you turned on
keeps running. After a reboot every pin starts LOW (off), unless inverted.
"""

import re
import shutil
import subprocess
import sys
from typing import Dict

# ============================================================================
# CONFIGURATION
# ============================================================================
FANS: Dict[str, dict] = {
    "peltier": {"pin": 24, "active_high": True},   # Peltier cooling fan
    "oxygen":  {"pin": 25, "active_high": True},   # oxygen replenishing fan
}
# ============================================================================

TOOL = shutil.which("pinctrl") or shutil.which("raspi-gpio")


def _run(*args: str) -> str:
    if not TOOL:
        raise RuntimeError("Neither 'pinctrl' nor 'raspi-gpio' was found on this system.")
    res = subprocess.run([TOOL, *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"{TOOL} {' '.join(args)} failed: {res.stderr.strip() or 'try sudo'}")
    return res.stdout


def set_fan(name: str, on: bool) -> None:
    cfg = FANS[name]
    high = on if cfg["active_high"] else not on
    _run("set", str(cfg["pin"]), "op", "dh" if high else "dl")


def fan_is_on(name: str) -> bool:
    cfg = FANS[name]
    out = _run("get", str(cfg["pin"]))
    m = re.search(r"\|\s*(hi|lo)\b", out) or re.search(r"level=([01])", out)
    if not m:
        raise RuntimeError(f"Could not read GPIO{cfg['pin']}: {out.strip()}")
    level_high = m.group(1) in ("hi", "1")
    return level_high if cfg["active_high"] else not level_high


def status() -> str:
    lines = []
    for name, cfg in FANS.items():
        lines.append(f"  {name:8s} (GPIO{cfg['pin']}): {'ON' if fan_is_on(name) else 'off'}")
    return "\n".join(lines)


def handle(parts) -> bool:
    """Run one command. Returns False if the user asked to quit."""
    cmd = parts[0].lower()
    if cmd in ("quit", "exit", "q"):
        return False
    if cmd == "status":
        print(status())
    elif cmd == "help":
        print(HELP)
    elif len(parts) == 2 and parts[1].lower() in ("on", "off") and (cmd in FANS or cmd == "all"):
        on = parts[1].lower() == "on"
        for name in (FANS if cmd == "all" else [cmd]):
            set_fan(name, on)
        print(status())
    else:
        print("Unrecognised command. Type 'help'.")
    return True


HELP = """Commands:
  peltier on|off     Peltier cooling fan (GPIO24)
  oxygen on|off      oxygen replenishing fan (GPIO25)
  all on|off         both fans
  status             show current state
  quit"""


def main() -> int:
    try:
        if len(sys.argv) > 1:
            handle(sys.argv[1:])
            return 0
        print(HELP)
        while True:
            try:
                line = input("fans> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if line and not handle(line.split()):
                break
    except RuntimeError as exc:
        print(f"Error: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
