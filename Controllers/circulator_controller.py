#!/usr/bin/env python3
"""
Dual fan controller: PCA9685 channels 0 and 1 -> Adafruit MOSFET driver boards -> fans
=======================================================================================

Both fans are ALWAYS in the same state: same speed, same on/off, same kick-start,
same auto-mode behaviour. There is no command that can set them differently, and
both channels are written in a single I2C transaction so they change together.

NO third-party Python packages: talks to the PCA9685 directly over /dev/i2c-1.

Wiring (one Adafruit MOSFET driver board per fan)
-------------------------------------------------
  PCA9685:  VCC -> 3V3, SDA -> GPIO2, SCL -> GPIO3, GND common with everything
  Fan A: channel 0 PWM pin -> MOSFET board "In"
  Fan B: channel 1 PWM pin -> MOSFET board "In"
  Each MOSFET board: GND -> common ground, V+ -> +12 V supply DIRECTLY
  (NOT from the PCA9685 V+ rail, which is only rated for about 6 V).
  Each fan: "+" -> board "+", "-" -> board "-".
  Boards are rated 1.5 A continuous, 3 A peak, so each fan must draw less than 1.5 A.

  This assumes simple 2-wire fans. For 3/4-wire PC fans do NOT PWM the power line.

Safety rules
------------
  * Only PCA9685 channels 0 and 1 can be written. Channels 2 and 3 are explicitly
    forbidden and every other channel is blocked by an allow-list.
  * Fan failures fail SAFE = fans ON (the opposite of the Peltier drivers): an
    unreadable temperature sensor in auto mode sets both fans to 100 %.
  * Small speeds that would stall a fan are raised to FAN_MIN_PERCENT, and a short
    full-speed kick-start is applied when spinning up from stopped.

Setup
-----
  sudo raspi-config -> Interface Options -> I2C -> enable
  sudo i2cdetect -y 1                                    # should show 40
  python3 fan_controller.py          (sudo only if you are not in the i2c group)
"""

import atexit
import fcntl
import logging
import os
import signal
import sys
import threading
import time
from typing import List, Optional, Sequence

# ============================================================================
# CONFIGURATION
# ============================================================================
I2C_BUS = 1
PCA9685_ADDRESS = 0x40

FAN_CHANNELS = (0, 1)                      # both always driven identically
ALLOWED_CHANNELS = frozenset({0, 1})
FORBIDDEN_CHANNELS = frozenset({2, 3})

# The PCA9685 frequency is chip-wide. 2-wire fans usually tolerate ~100 Hz to
# 1 kHz; lower = less switching heat but can whine/pulse, higher = smoother.
PWM_FREQUENCY_HZ = 1000

FAN_MIN_PERCENT = 30.0           # lowest speed where YOUR fans reliably spin
KICK_START_PERCENT = 100.0
KICK_START_SECONDS = 0.6
KICK_START_BELOW_PERCENT = 60.0  # only kick-start when the target is below this

# --- Auto mode (needs DS18B20 sensors on the heatsinks) ---------------------
SENSOR_IDS: List[str] = []       # e.g. ["28-0123456789ab", "28-0123456789cd"]
AUTO_ON_C = 32.0                 # fans turn on above this
AUTO_OFF_C = 29.0                # fans turn off below this (hysteresis)
AUTO_FULL_C = 50.0               # 100 % at/above this
AUTO_INTERVAL_S = 2.0
AUTO_MAX_READ_FAILURES = 2       # consecutive failures -> fans 100 %

# What the fans do when this script exits while in AUTO mode (manual mode leaves
# the fans exactly as set, because the PCA9685 keeps its last output).
FAN_EXIT_PERCENT_FROM_AUTO = 100.0
# ============================================================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("fan")

I2C_SLAVE = 0x0703
MODE1, MODE2, PRESCALE, LED0_ON_L = 0x00, 0x01, 0xFE, 0x06


class GuardedPCA9685:
    """Minimal PCA9685 driver. Its only output method writes a GROUP of
    allow-listed channels with one identical value in one I2C transaction."""

    def __init__(self, bus: int, address: int, freq_hz: int) -> None:
        if ALLOWED_CHANNELS & FORBIDDEN_CHANNELS:
            raise ValueError("A channel cannot be both allowed and forbidden")
        for ch in FAN_CHANNELS:
            if ch in FORBIDDEN_CHANNELS or ch not in ALLOWED_CHANNELS:
                raise ValueError(f"Fan channel {ch} is forbidden or not allow-listed")
        self._fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        fcntl.ioctl(self._fd, I2C_SLAVE, address)
        self._write(MODE2, 0x04)                      # totem-pole outputs
        self._set_frequency(freq_hz)

    def _write(self, reg: int, *values: int) -> None:
        os.write(self._fd, bytes([reg, *values]))

    def _set_frequency(self, freq_hz: int) -> None:
        prescale = int(round(25_000_000 / (4096 * freq_hz))) - 1
        prescale = max(3, min(255, prescale))
        self._write(MODE1, 0x10)                      # sleep (required to set prescale)
        self._write(PRESCALE, prescale)
        self._write(MODE1, 0x20)                      # wake, auto-increment on
        time.sleep(0.005)
        self._write(MODE1, 0xA0)                      # restart + auto-increment

    @staticmethod
    def _check(channel: int) -> None:
        if channel in FORBIDDEN_CHANNELS:
            raise PermissionError(f"PCA9685 channel {channel} is FORBIDDEN")
        if channel not in ALLOWED_CHANNELS:
            raise PermissionError(f"PCA9685 channel {channel} is not in the allow-list")

    @staticmethod
    def _encode(fraction: float):
        fraction = max(0.0, min(1.0, float(fraction)))
        if fraction <= 0.0:
            return 0, 0x1000                          # full OFF bit
        if fraction >= 1.0:
            return 0x1000, 0                          # full ON bit
        return 0, int(round(fraction * 4095))

    def set_group(self, channels: Sequence[int], fraction: float) -> None:
        """Give every channel in the group the SAME duty. Neighbouring channels
        are written in one auto-incremented I2C transaction, so they update together."""
        chans = sorted(set(channels))
        for ch in chans:
            self._check(ch)
        on, off = self._encode(fraction)
        run: List[int] = []
        for ch in chans:
            if run and ch != run[-1] + 1:
                self._write_run(run, on, off)
                run = []
            run.append(ch)
        if run:
            self._write_run(run, on, off)

    def _write_run(self, run: List[int], on: int, off: int) -> None:
        payload: List[int] = []
        for _ in run:
            payload += [on & 0xFF, on >> 8, off & 0xFF, off >> 8]
        self._write(LED0_ON_L + 4 * run[0], *payload)

    def close(self) -> None:
        try:
            os.close(self._fd)
        except Exception:
            pass


def read_ds18b20(sensor_id: str) -> float:
    with open(f"/sys/bus/w1/devices/{sensor_id}/w1_slave", "r") as f:
        lines = f.read().strip().splitlines()
    if len(lines) < 2 or not lines[0].endswith("YES"):
        raise IOError("CRC check failed")
    return int(lines[1].split("t=")[1]) / 1000.0


class FanController:
    def __init__(self) -> None:
        self._pca = GuardedPCA9685(I2C_BUS, PCA9685_ADDRESS, PWM_FREQUENCY_HZ)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._percent = 0.0
        self._auto = False
        self._auto_on = False
        self._temp: Optional[float] = None
        self._failures = 0
        self._closed = False
        self._pca.set_group(FAN_CHANNELS, 0.0)
        self._thread = threading.Thread(target=self._auto_loop, name="fan-auto", daemon=True)
        self._thread.start()
        log.info("Fan controller ready (PCA9685 0x%02X, channels %s together, %d Hz).",
                 PCA9685_ADDRESS, list(FAN_CHANNELS), PWM_FREQUENCY_HZ)

    # ---------------------------------------------------------------- API
    def set_percent(self, percent: float) -> float:
        """Manual speed for BOTH fans, 0 = off. Leaves auto mode."""
        with self._lock:
            if percent != percent or percent < 0 or percent > 100:
                raise ValueError("Fan speed must be 0 - 100")
            self._auto = False
            return self._apply(percent)

    def set_auto(self) -> None:
        with self._lock:
            if not SENSOR_IDS:
                raise RuntimeError("No temperature sensors configured (SENSOR_IDS is empty).")
            self._auto = True
            self._auto_on = self._percent > 0
            self._failures = 0

    def status(self) -> str:
        with self._lock:
            mode = "AUTO" if self._auto else "manual"
            temp = f"{self._temp:.1f} C" if self._temp is not None else "n/a"
            return (f"Fans (channels {list(FAN_CHANNELS)}): {self._percent:.0f} %  "
                    f"mode={mode}  max sensor temp={temp}")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=3.0)
        with self._lock:
            if self._auto:
                self._apply(FAN_EXIT_PERCENT_FROM_AUTO)
                log.info("Exited from AUTO: fans left at %.0f %%.", FAN_EXIT_PERCENT_FROM_AUTO)
            else:
                log.info("Fans left at %.0f %% (the PCA9685 keeps its last output).", self._percent)
        self._pca.close()

    # ---------------------------------------------------------- internals
    def _apply(self, percent: float) -> float:
        """The ONLY place fan outputs are written; always writes both channels."""
        if 0 < percent < FAN_MIN_PERCENT:
            log.info("%.0f %% would stall the fans; using minimum %.0f %%.", percent, FAN_MIN_PERCENT)
            percent = FAN_MIN_PERCENT
        if percent > 0 and self._percent == 0 and percent < KICK_START_BELOW_PERCENT:
            self._pca.set_group(FAN_CHANNELS, KICK_START_PERCENT / 100.0)   # spin-up kick
            time.sleep(KICK_START_SECONDS)
        self._pca.set_group(FAN_CHANNELS, percent / 100.0)
        self._percent = percent
        return percent

    def _read_max_temp(self) -> Optional[float]:
        temps = []
        for sid in SENSOR_IDS:
            try:
                temps.append(read_ds18b20(sid))
            except Exception as exc:
                log.warning("Sensor %s read failed: %s", sid, exc)
                return None                       # any missing sensor = treat as failure
        return max(temps) if temps else None

    def _auto_loop(self) -> None:
        while not self._stop.wait(AUTO_INTERVAL_S):
            with self._lock:
                if not self._auto:
                    continue
            temp = self._read_max_temp()          # slow call, outside the lock
            with self._lock:
                if not self._auto:
                    continue
                try:
                    self._temp = temp
                    if temp is None:
                        self._failures += 1
                        if self._failures >= AUTO_MAX_READ_FAILURES and self._percent < 100:
                            log.error("Temperature unreadable: fans set to 100 %% (fail-safe).")
                            self._apply(100.0)
                        continue
                    self._failures = 0
                    if temp >= AUTO_ON_C:
                        self._auto_on = True
                    elif temp <= AUTO_OFF_C:
                        self._auto_on = False
                    if not self._auto_on:
                        target = 0.0
                    else:
                        span = max(0.1, AUTO_FULL_C - AUTO_ON_C)
                        frac = max(0.0, min(1.0, (temp - AUTO_ON_C) / span))
                        target = FAN_MIN_PERCENT + frac * (100.0 - FAN_MIN_PERCENT)
                    if abs(target - self._percent) >= 1.0:
                        self._apply(target)
                except Exception as exc:
                    log.error("Auto loop error: %s. Fans set to 100 %%.", exc)
                    try:
                        self._apply(100.0)
                    except Exception:
                        pass


HELP = """Commands (both fans always get the same setting):
  fan <0-100>   fan speed in percent (0 = off)
  on / off      100 % / 0 %
  auto          follow heatsink temperature (needs SENSOR_IDS)
  status
  help / quit"""


def _sigterm(_signum, _frame):
    raise SystemExit(0)


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1].lower() == "off":
        pca = GuardedPCA9685(I2C_BUS, PCA9685_ADDRESS, PWM_FREQUENCY_HZ)
        pca.set_group(FAN_CHANNELS, 0.0)
        pca.close()
        print("Both fans off.")
        return 0

    fan = FanController()
    atexit.register(fan.close)
    signal.signal(signal.SIGTERM, _sigterm)

    print(HELP)
    try:
        while True:
            try:
                line = input("fan> ").strip().lower()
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
                    print(fan.status())
                elif cmd == "on":
                    fan.set_percent(100)
                elif cmd == "off":
                    fan.set_percent(0)
                elif cmd == "auto":
                    fan.set_auto()
                    print("Auto mode on.")
                elif cmd == "fan" and len(parts) == 2:
                    print(f"Both fans -> {fan.set_percent(float(parts[1])):.0f} %")
                else:
                    print("Unrecognised command. Type 'help'.")
            except (ValueError, RuntimeError, PermissionError) as exc:
                print(f"Error: {exc}")
    except KeyboardInterrupt:
        print()
    finally:
        fan.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
