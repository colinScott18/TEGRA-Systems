#!/usr/bin/env python3
"""
Peltier (TEC1-12706) hot/cold controller, Raspberry Pi 3B+, hardware PWM @ 25 kHz
NO third-party Python packages: uses kernel PWM (/sys/class/pwm) + `pinctrl`.
=================================================================================

Wiring (BCM GPIO numbers)
-------------------------
  Module 1 (BTS7960):  LPWM <- GPIO12 (PWM0)   RPWM <- GPIO13 (PWM1)
                       R_EN <- GPIO5            L_EN <- GPIO6
  Module 2 (BTS7960):  LPWM <- GPIO18 (PWM0)   RPWM <- GPIO19 (PWM1)
                       R_EN <- GPIO17           L_EN <- GPIO27

  GPIO12 & GPIO18 are two pins of the SAME hardware channel (PWM0); GPIO13 &
  GPIO19 are two pins of the SAME channel (PWM1). Both modules therefore get
  identical PWM; they can only be individually switched with their EN pins.

Rules enforced in software
--------------------------
  * Only ONE side (RPWM pair or LPWM pair) is ever in PWM mode. The other side's
    pins are forced to plain GPIO outputs held LOW *before* the active side starts.
  * Direction change: ramp to 0 -> outputs low -> drivers disabled -> dwell ->
    drivers enabled -> ramp up in the new direction.
  * Duty cap (supply-voltage based), soft start/stop ramp, optional DS18B20
    over-temperature shutdown, latched faults, and shutdown on exit/Ctrl-C/SIGTERM.

One-time setup
--------------
  1. Edit /boot/firmware/config.txt (sudo nano), add at the end:
         dtoverlay=pwm-2chan
         dtparam=audio=off
     (remove any pigpio-related changes). Then: sudo reboot
  2. After reboot, check:  cat /sys/class/pwm/pwmchip0/npwm     -> should print 2
  3. Run as root (needed for /sys/class/pwm and pinctrl):
         sudo python3 peltier_controller_sysfs.py
     To force everything off at any time (e.g. after a crash):
         sudo python3 peltier_controller_sysfs.py off
"""

import atexit
import glob
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

# ============================================================================
# CONFIGURATION -- review every value before powering up
# ============================================================================

PWM_FREQUENCY_HZ = 25000

RPWM_PINS = (13, 19)     # PWM1 on both pins
LPWM_PINS = (12, 18)     # PWM0 on both pins

# Which BTS7960 input produces COLD on your Peltier face of interest.
# Calibrate at low duty: run "cold 10", feel the face, flip this if it is hot.
# (If the two modules turn out opposite, swap the two Peltier leads on one.)
COLD_USES = "RPWM"       # "RPWM" or "LPWM"

PWM_CHIP: Optional[str] = None   # e.g. "pwmchip0"; None = auto-detect

# --- Electrical limits (TEC1-12706: Vmax ~14.4-15.4 V, Imax ~6-6.4 A) -------
SUPPLY_VOLTAGE_V = 12.0
TEC_MAX_AVG_VOLTAGE_V = 12.0
ABS_MAX_DUTY_PERCENT = 50.0          # ~10 V average on a 12 V supply (~5 A)

RAMP_RATE_PCT_PER_S = 10.0           # soft start / stop
DIRECTION_DWELL_S = 15.0             # pause at zero before reversing direction

# --- Over-temperature protection (strongly recommended) --------------------
# Both faces swap roles when you reverse, so put a DS18B20 on each heatsink.
# IDs look like "28-0123456789ab". Needs dtoverlay=w1-gpio (uses GPIO4).
MAX_TEMP_C = 60.0
TEMP_CHECK_INTERVAL_S = 2.0
MAX_TEMP_READ_FAILURES = 3

LOOP_INTERVAL_S = 0.1


@dataclass
class ModuleConfig:
    number: int
    r_en_pin: int
    l_en_pin: int
    sensor_ids: List[str] = field(default_factory=list)


MODULES: List[ModuleConfig] = [
    ModuleConfig(number=1, r_en_pin=5,  l_en_pin=6,  sensor_ids=[]),
    ModuleConfig(number=2, r_en_pin=17, l_en_pin=27, sensor_ids=[]),
]

# ============================================================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("peltier")

MAX_DUTY_PERCENT = min(ABS_MAX_DUTY_PERCENT, 100.0 * TEC_MAX_AVG_VOLTAGE_V / SUPPLY_VOLTAGE_V)

# Hardware PWM channel and ALT function for each usable GPIO (Pi 3B+).
HW_PWM_CHANNEL = {12: 0, 18: 0, 13: 1, 19: 1}
ALT_FUNCTION = {12: "a0", 13: "a0", 18: "a5", 19: "a5"}


def _validate_config() -> None:
    if COLD_USES not in ("RPWM", "LPWM"):
        raise ValueError("COLD_USES must be 'RPWM' or 'LPWM'")
    for pin in RPWM_PINS + LPWM_PINS:
        if pin not in HW_PWM_CHANNEL:
            raise ValueError(f"GPIO{pin} is not a hardware PWM pin")
    if len({HW_PWM_CHANNEL[p] for p in RPWM_PINS}) != 1:
        raise ValueError("RPWM pins must belong to one hardware PWM channel")
    if len({HW_PWM_CHANNEL[p] for p in LPWM_PINS}) != 1:
        raise ValueError("LPWM pins must belong to one hardware PWM channel")
    if HW_PWM_CHANNEL[RPWM_PINS[0]] == HW_PWM_CHANNEL[LPWM_PINS[0]]:
        raise ValueError("RPWM and LPWM must be on DIFFERENT hardware PWM channels")
    pins = list(RPWM_PINS) + list(LPWM_PINS)
    for m in MODULES:
        pins += [m.r_en_pin, m.l_en_pin]
    if len(set(pins)) != len(pins):
        raise ValueError("A GPIO pin is used more than once")
    if MAX_DUTY_PERCENT <= 0:
        raise ValueError("MAX_DUTY_PERCENT must be positive")


# ----------------------------------------------------------------------------
# Low-level hardware access (kernel PWM + pinctrl)
# ----------------------------------------------------------------------------
class Hardware:
    def __init__(self) -> None:
        if os.geteuid() != 0:
            raise PermissionError("Run as root: sudo python3 peltier_controller_sysfs.py")
        self._tool = shutil.which("pinctrl") or shutil.which("raspi-gpio")
        if not self._tool:
            raise RuntimeError("Neither 'pinctrl' nor 'raspi-gpio' was found.")
        self._chip_path = self._find_chip()
        self._period_ns = int(round(1e9 / PWM_FREQUENCY_HZ))
        self._ready = set()       # PWM channels exported + configured

    @staticmethod
    def _find_chip() -> str:
        if PWM_CHIP:
            return f"/sys/class/pwm/{PWM_CHIP}"
        for path in sorted(glob.glob("/sys/class/pwm/pwmchip*")):
            try:
                with open(f"{path}/npwm") as f:
                    if int(f.read().strip()) == 2:
                        return path
            except Exception:
                continue
        raise RuntimeError("No 2-channel PWM chip found in /sys/class/pwm. Did you add "
                           "'dtoverlay=pwm-2chan' to /boot/firmware/config.txt and reboot?")

    @staticmethod
    def _write(path: str, value) -> None:
        with open(path, "w") as f:
            f.write(str(value))

    def _gpio(self, *args: str) -> None:
        res = subprocess.run([self._tool, "set", *args], stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"{self._tool} set {' '.join(args)} failed: {res.stderr.strip()}")

    # --- GPIO ---
    def gpio_low(self, pin: int) -> None:
        self._gpio(str(pin), "op", "dl")

    def gpio_high(self, pin: int) -> None:
        self._gpio(str(pin), "op", "dh")

    def gpio_pwm_function(self, pin: int) -> None:
        self._gpio(str(pin), ALT_FUNCTION[pin])

    # --- PWM channel ---
    def pwm_setup(self, ch: int) -> None:
        """Export + configure a channel at 0 % duty, enabled."""
        pwm = f"{self._chip_path}/pwm{ch}"
        if not os.path.isdir(pwm):
            self._write(f"{self._chip_path}/export", ch)
            for _ in range(50):
                if os.path.exists(f"{pwm}/enable"):
                    break
                time.sleep(0.02)
            else:
                raise RuntimeError(f"PWM channel {ch} did not appear after export")
        self._write(f"{pwm}/enable", 0)
        self._write(f"{pwm}/duty_cycle", 0)
        self._write(f"{pwm}/period", self._period_ns)
        self._write(f"{pwm}/enable", 1)
        self._ready.add(ch)

    def pwm_duty(self, ch: int, percent: float) -> None:
        percent = max(0.0, min(MAX_DUTY_PERCENT, percent))
        self._write(f"{self._chip_path}/pwm{ch}/duty_cycle", int(self._period_ns * percent / 100.0))

    def pwm_disable(self, ch: int) -> None:
        pwm = f"{self._chip_path}/pwm{ch}"
        if os.path.isdir(pwm):
            self._write(f"{pwm}/duty_cycle", 0)
            self._write(f"{pwm}/enable", 0)
        self._ready.discard(ch)


def read_ds18b20(sensor_id: str) -> float:
    with open(f"/sys/bus/w1/devices/{sensor_id}/w1_slave", "r") as f:
        lines = f.read().strip().splitlines()
    if len(lines) < 2 or not lines[0].endswith("YES"):
        raise IOError("CRC check failed")
    return int(lines[1].split("t=")[1]) / 1000.0


# ----------------------------------------------------------------------------
# Controller
# ----------------------------------------------------------------------------
class PeltierController:
    def __init__(self) -> None:
        _validate_config()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._closed = False
        self._fault: Optional[str] = None
        self._hw = Hardware()

        self._cmd_dir: Optional[str] = None      # "cold" / "hot" / None
        self._cmd_pct = 0.0
        self._active_dir: Optional[str] = None   # direction currently energised
        self._duty = 0.0                         # percent actually output
        self._pwm_side: Optional[str] = None     # "RPWM" / "LPWM" / None (all hard-low)
        self._last_dir: Optional[str] = None
        self._zero_since = 0.0
        self._module_on: Dict[int, bool] = {m.number: True for m in MODULES}
        self._en_state: Dict[int, bool] = {m.number: False for m in MODULES}
        self._temps: Dict[str, Optional[float]] = {}
        self._temp_failures: Dict[str, int] = {}

        # Safe initial state: everything off and driven low.
        for ch in (0, 1):
            self._hw.pwm_disable(ch)
        for pin in RPWM_PINS + LPWM_PINS:
            self._hw.gpio_low(pin)
        for m in MODULES:
            self._hw.gpio_low(m.r_en_pin)
            self._hw.gpio_low(m.l_en_pin)

        if not any(m.sensor_ids for m in MODULES):
            log.warning("No temperature sensors configured: NO over-temperature protection. "
                        "Keep the heatsink fans running!")

        self._thread = threading.Thread(target=self._run, name="control-loop", daemon=True)
        self._thread.start()
        log.info("Ready. PWM %d Hz, duty cap %.1f %% (~%.1f V average), dwell %.0f s.",
                 PWM_FREQUENCY_HZ, MAX_DUTY_PERCENT,
                 SUPPLY_VOLTAGE_V * MAX_DUTY_PERCENT / 100.0, DIRECTION_DWELL_S)

    # ------------------------------------------------------------------ API
    def set_output(self, direction: str, percent: float) -> float:
        with self._lock:
            if self._fault:
                raise RuntimeError(f"Fault latched: {self._fault}. Type 'reset' after fixing it.")
            if direction not in ("cold", "hot"):
                raise ValueError("Direction must be 'cold' or 'hot'")
            if percent != percent:
                raise ValueError("Percent must be a number")
            if percent < 0:
                raise ValueError("Percent cannot be negative; use 'cold' or 'hot' for direction")
            if percent > MAX_DUTY_PERCENT:
                log.warning("%.1f %% exceeds the safety cap, clamping to %.1f %%",
                            percent, MAX_DUTY_PERCENT)
                percent = MAX_DUTY_PERCENT
            if percent == 0:
                self._cmd_dir, self._cmd_pct = None, 0.0
            else:
                self._cmd_dir, self._cmd_pct = direction, percent
                if self._active_dir and self._active_dir != direction:
                    log.info("Direction change: ramping down, then %.0f s dwell, then %s.",
                             DIRECTION_DWELL_S, direction)
            return percent

    def off(self) -> None:
        with self._lock:
            self._cmd_dir, self._cmd_pct = None, 0.0

    def set_module(self, number: int, on: bool) -> None:
        with self._lock:
            if number not in self._module_on:
                raise KeyError(f"Unknown module {number}")
            if on and self._active_dir is not None:
                raise RuntimeError("Turn the output off first, then re-enable the module.")
            self._module_on[number] = on
            if not on:
                self._set_en(number, False)

    def emergency_stop(self, reason: str) -> None:
        with self._lock:
            if self._fault is None:
                log.error("EMERGENCY STOP: %s", reason)
                self._fault = reason
            self._force_off()

    def reset_fault(self) -> None:
        with self._lock:
            if self._fault:
                log.info("Clearing fault: %s", self._fault)
            self._fault = None
            self._temp_failures.clear()

    def status(self) -> str:
        with self._lock:
            want = f"{self._cmd_dir} {self._cmd_pct:.1f} %" if self._cmd_dir else "off"
            now = (f"{self._active_dir} {self._duty:.1f} % (~{SUPPLY_VOLTAGE_V * self._duty / 100:.1f} V)"
                   if self._active_dir else "off")
            lines = [f"Fault: {self._fault or 'none'}   cap {MAX_DUTY_PERCENT:.1f} %",
                     f"Commanded: {want}",
                     f"Output:    {now}"]
            if self._active_dir is None and self._cmd_dir and self._last_dir not in (None, self._cmd_dir):
                left = DIRECTION_DWELL_S - (time.monotonic() - self._zero_since)
                if left > 0:
                    lines.append(f"Waiting {left:.0f} s before reversing")
            for m in MODULES:
                lines.append(f"  Module {m.number}: enabled={'yes' if self._module_on[m.number] else 'no'}  "
                             f"driver={'ON' if self._en_state[m.number] else 'off'}")
            for sid, t in self._temps.items():
                lines.append(f"  Sensor {sid}: {t:.1f} C" if t is not None else f"  Sensor {sid}: n/a")
            return "\n".join(lines)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=3.0)
        with self._lock:
            self._force_off()
        log.info("All outputs off. Controller closed.")

    # ------------------------------------------------------------ hardware
    @staticmethod
    def _side_pins(side: str):
        return RPWM_PINS if side == "RPWM" else LPWM_PINS

    def _force_low(self, side: str) -> None:
        pins = self._side_pins(side)
        self._hw.pwm_disable(HW_PWM_CHANNEL[pins[0]])
        for pin in pins:
            self._hw.gpio_low(pin)

    @staticmethod
    def _dir_to_side(direction: str) -> str:
        hot_side = "LPWM" if COLD_USES == "RPWM" else "RPWM"
        return COLD_USES if direction == "cold" else hot_side

    def _drive(self, direction: Optional[str], duty_pct: float) -> None:
        """Interlocked output: both sides go low BEFORE the wanted side starts."""
        side = self._dir_to_side(direction) if direction else None
        if side != self._pwm_side:
            self._force_low("RPWM")
            self._force_low("LPWM")
            self._pwm_side = None
            if side is not None:
                pins = self._side_pins(side)
                ch = HW_PWM_CHANNEL[pins[0]]
                self._hw.pwm_setup(ch)                 # at 0 % duty
                for pin in pins:
                    self._hw.gpio_pwm_function(pin)    # connect pins to the PWM channel
                self._pwm_side = side
        if side is not None:
            self._hw.pwm_duty(HW_PWM_CHANNEL[self._side_pins(side)[0]], duty_pct)

    def _set_en(self, number: int, on: bool) -> None:
        m = next(x for x in MODULES if x.number == number)
        for pin in (m.r_en_pin, m.l_en_pin):
            (self._hw.gpio_high if on else self._hw.gpio_low)(pin)
        self._en_state[number] = on

    def _force_off(self) -> None:
        """Immediate off. One failure never blocks the remaining steps."""
        self._cmd_dir, self._cmd_pct = None, 0.0
        try:
            self._drive(None, 0.0)
        except Exception as exc:
            log.error("PWM off failed: %s", exc)
        for m in MODULES:
            try:
                self._set_en(m.number, False)
            except Exception as exc:
                log.error("Could not disable module %d: %s", m.number, exc)
        if self._active_dir is not None:
            self._last_dir = self._active_dir
            self._zero_since = time.monotonic()
        self._active_dir = None
        self._duty = 0.0

    # ------------------------------------------------------- control loop
    def _read_temperatures(self) -> Dict[str, Optional[float]]:
        result: Dict[str, Optional[float]] = {}
        for m in MODULES:
            for sid in m.sensor_ids:
                try:
                    result[sid] = read_ds18b20(sid)
                except Exception as exc:
                    log.warning("Sensor %s read failed: %s", sid, exc)
                    result[sid] = None
        return result

    def _evaluate_temperatures(self, temps: Dict[str, Optional[float]]) -> None:
        for sid, t in temps.items():
            self._temps[sid] = t
            if t is None:
                self._temp_failures[sid] = self._temp_failures.get(sid, 0) + 1
                if self._temp_failures[sid] >= MAX_TEMP_READ_FAILURES:
                    self.emergency_stop(f"Sensor {sid} unreadable")
                    return
                continue
            self._temp_failures[sid] = 0
            if t >= MAX_TEMP_C:
                self.emergency_stop(f"Sensor {sid} at {t:.1f} C (limit {MAX_TEMP_C:.0f} C)")
                return

    def _tick(self, dt: float, now: float) -> None:
        if self._fault:
            return
        want_dir, want_pct = self._cmd_dir, self._cmd_pct

        # Idle: decide whether to start.
        if self._active_dir is None:
            if not want_dir or want_pct <= 0:
                return
            if not any(self._module_on.values()):
                return
            if (self._last_dir not in (None, want_dir)
                    and now - self._zero_since < DIRECTION_DWELL_S):
                return  # still in dwell
            self._active_dir = want_dir
            self._duty = 0.0
            self._drive(want_dir, 0.0)            # PWM at 0 first...
            for m in MODULES:                      # ...then enable the drivers
                if self._module_on[m.number]:
                    self._set_en(m.number, True)

        # Active: ramp toward the desired duty (0 if direction no longer matches).
        desired = want_pct if want_dir == self._active_dir else 0.0
        step = RAMP_RATE_PCT_PER_S * dt
        if self._duty < desired:
            self._duty = min(desired, self._duty + step)
        elif self._duty > desired:
            self._duty = max(desired, self._duty - step)

        if desired == 0.0 and self._duty < 0.05:
            self._drive(None, 0.0)                 # outputs low first...
            for m in MODULES:                      # ...then drivers off
                self._set_en(m.number, False)
            self._last_dir = self._active_dir
            self._zero_since = now
            self._active_dir = None
            self._duty = 0.0
        else:
            self._drive(self._active_dir, self._duty)

    def _run(self) -> None:
        last = time.monotonic()
        last_temp = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            dt = now - last
            last = now
            try:
                temps = None
                if now - last_temp >= TEMP_CHECK_INTERVAL_S:
                    temps = self._read_temperatures()   # slow; done without the lock
                    last_temp = now
                with self._lock:
                    if temps:
                        self._evaluate_temperatures(temps)
                    self._tick(dt, now)
            except Exception as exc:
                self.emergency_stop(f"control loop error: {exc}")
            self._stop.wait(LOOP_INTERVAL_S)


def safe_off() -> None:
    """Force every output off without starting the controller (use after a crash)."""
    _validate_config()
    hw = Hardware()
    for ch in (0, 1):
        try:
            hw.pwm_disable(ch)
        except Exception as exc:
            log.error("pwm_disable(%d): %s", ch, exc)
    pins = list(RPWM_PINS) + list(LPWM_PINS)
    for m in MODULES:
        pins += [m.r_en_pin, m.l_en_pin]
    for pin in pins:
        try:
            hw.gpio_low(pin)
        except Exception as exc:
            log.error("gpio_low(%d): %s", pin, exc)
    print("All PWM and enable pins driven low.")


HELP = """Commands:
  cold <percent>        cooling at this intensity (0 = off), ramped
  hot <percent>         heating at this intensity (0 = off), ramped
  off                   ramp down to 0
  stop                  immediate emergency stop (latches a fault)
  reset                 clear a latched fault
  module <1|2> <on|off> enable/disable one module's driver (enable only while output is off)
  status                show state
  help / quit"""


def _sigterm(_signum, _frame):
    raise SystemExit(0)


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1].lower() == "off":
        safe_off()
        return 0

    controller = PeltierController()
    atexit.register(controller.close)
    signal.signal(signal.SIGTERM, _sigterm)

    print(HELP)
    try:
        while True:
            try:
                line = input("peltier> ").strip()
            except EOFError:
                break
            if not line:
                continue
            parts = line.lower().split()
            cmd = parts[0]
            try:
                if cmd in ("quit", "exit", "q"):
                    break
                elif cmd == "help":
                    print(HELP)
                elif cmd == "status":
                    print(controller.status())
                elif cmd == "off":
                    controller.off()
                elif cmd == "stop":
                    controller.emergency_stop("manual emergency stop")
                elif cmd == "reset":
                    controller.reset_fault()
                elif cmd in ("cold", "hot") and len(parts) == 2:
                    applied = controller.set_output(cmd, float(parts[1]))
                    print(f"{cmd} target -> {applied:.1f} %")
                elif cmd == "module" and len(parts) == 3 and parts[2] in ("on", "off"):
                    controller.set_module(int(parts[1]), parts[2] == "on")
                else:
                    print("Unrecognised command. Type 'help'.")
            except (ValueError, KeyError, RuntimeError) as exc:
                print(f"Error: {exc}")
    except KeyboardInterrupt:
        print()
    finally:
        controller.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
