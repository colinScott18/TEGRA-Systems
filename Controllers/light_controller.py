#!/usr/bin/env python3
"""
Light PWM controller: PCA9685 channel 15 -> MOSFET / LED driver -> light
========================================================================

NO third-party Python packages: talks to the PCA9685 directly over /dev/i2c-1.

Usage
-----
  python3 light_controller.py 60            set brightness to 60 % and exit (light stays at 60 %)
  python3 light_controller.py on            100 %
  python3 light_controller.py off           0 %
  python3 light_controller.py fade 80 10    fade to 80 % over 10 seconds
  python3 light_controller.py boot          boot-up animation: starts from off and ramps the light
                                            up in 0.1 % steps, with a changing speed (see BOOT_*)
  python3 light_controller.py boot 80 10    same, ending at 80 % over 10 seconds
  python3 light_controller.py status        read the current brightness back from the chip
  python3 light_controller.py               interactive prompt

Because the PCA9685 generates the PWM itself, the light keeps its brightness
after this script exits. `status` reads the real value back from the chip, so it
is correct even if another run set it.

Shared chip safety
------------------
  * Only channel 15 can be written. Every other channel (the fans on 0/1, the
    pumps on 4/5/6, and the forbidden 2/3) is blocked by an allow-list, so this
    script cannot disturb them.
  * The PCA9685 PWM frequency is chip-wide and is shared with the fan and pump
    scripts (1 kHz). This script leaves it alone when it is already set, because
    reprogramming it briefly interrupts ALL outputs. Keep PWM_FREQUENCY_HZ equal
    in every script.

Wiring
------
  PCA9685 channel 15 PWM pin -> MOSFET / LED-driver input ("In")
  The load supply goes to the driver board's own V+ (NOT the PCA9685 V+ rail),
  with a ground shared with the Pi and PCA9685. Use a logic-level MOSFET, and a
  10 kohm pull-down from its gate to ground so the light stays off if the PCA9685
  resets.

Setup
-----
  sudo raspi-config -> Interface Options -> I2C -> enable
  sudo i2cdetect -y 1                                    # should show 40
"""

import fcntl
import math
import os
import sys
import time

# ============================================================================
# CONFIGURATION
# ============================================================================
I2C_BUS = 1
PCA9685_ADDRESS = 0x40
PWM_FREQUENCY_HZ = 1000          # must match fan_controller.py and pump_controller.py

LIGHT_CHANNEL = 15
ALLOWED_CHANNELS = frozenset({15})

MAX_PERCENT = 100.0              # brightness cap (lower it to protect the light / limit heat)
GAMMA = 1.0                      # 1.0 = percent is the plain duty cycle.
                                 # ~2.2 makes steps look even to the eye (50 % looks half as bright).
MAX_FADE_SECONDS = 3600.0
FADE_STEP_S = 0.02

# --- Boot-up animation -------------------------------------------------------
BOOT_TARGET_PERCENT = 100.0      # where the animation ends (capped by MAX_PERCENT)
BOOT_SECONDS = 6.0               # total length of the animation
BOOT_STEP_PERCENT = 0.1          # brightness increment per step (the chip resolves ~0.024 %)
BOOT_PROFILE = "ease_in_out"     # "ease_in_out": slow start, speeds up, slows near the end
                                 # "ease_in":     slow start, keeps speeding up to the end
BOOT_MIN_SPEED = 0.15            # speed at the slowest point, as a fraction of the fastest (0-1)
# ============================================================================

I2C_SLAVE = 0x0703
MODE1, MODE2, PRESCALE, LED0_ON_L = 0x00, 0x01, 0xFE, 0x06


class GuardedPCA9685:
    """Minimal PCA9685 driver that can only ever touch allow-listed channels."""

    def __init__(self, bus: int, address: int, freq_hz: int) -> None:
        self._fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        try:
            fcntl.ioctl(self._fd, I2C_SLAVE, address)
            self._write(MODE2, 0x04)                      # totem-pole outputs
            self._ensure_frequency(freq_hz)
        except Exception:
            self.close()
            raise

    # --- raw access (overridable for testing) ---
    def _write(self, reg: int, *values: int) -> None:
        os.write(self._fd, bytes([reg, *values]))

    def _read_block(self, reg: int, n: int) -> bytes:
        os.write(self._fd, bytes([reg]))
        return os.read(self._fd, n)

    def _ensure_frequency(self, freq_hz: int) -> None:
        prescale = max(3, min(255, int(round(25_000_000 / (4096 * freq_hz))) - 1))
        if self._read_block(PRESCALE, 1)[0] == prescale and (self._read_block(MODE1, 1)[0] & 0x30) == 0x20:
            return                                        # already running: don't glitch other outputs
        self._write(MODE1, 0x10)                          # sleep (required to set prescale)
        self._write(PRESCALE, prescale)
        self._write(MODE1, 0x20)                          # wake, auto-increment on
        time.sleep(0.005)
        self._write(MODE1, 0xA0)                          # restart + auto-increment

    @staticmethod
    def _check(channel: int) -> None:
        if channel not in ALLOWED_CHANNELS:
            raise PermissionError(f"PCA9685 channel {channel} is not allowed in this script "
                                  f"(only {sorted(ALLOWED_CHANNELS)})")

    def set_fraction(self, channel: int, fraction: float) -> None:
        self._check(channel)
        counts = int(round(max(0.0, min(1.0, fraction)) * 4096))
        if counts <= 0:
            on, off = 0, 0x1000                           # full OFF bit
        elif counts >= 4096:
            on, off = 0x1000, 0                           # full ON bit
        else:
            on, off = 0, counts
        self._write(LED0_ON_L + 4 * channel, on & 0xFF, on >> 8, off & 0xFF, off >> 8)

    def get_fraction(self, channel: int) -> float:
        self._check(channel)
        b = self._read_block(LED0_ON_L + 4 * channel, 4)
        on = (b[1] << 8) | b[0]
        off = (b[3] << 8) | b[2]
        if off & 0x1000:
            return 0.0
        if on & 0x1000:
            return 1.0
        return ((off - on) % 4096) / 4096.0

    def close(self) -> None:
        try:
            os.close(self._fd)
        except Exception:
            pass


class Light:
    def __init__(self) -> None:
        self._pca = GuardedPCA9685(I2C_BUS, PCA9685_ADDRESS, PWM_FREQUENCY_HZ)

    def get_percent(self) -> float:
        fraction = self._pca.get_fraction(LIGHT_CHANNEL)
        return 100.0 * (fraction ** (1.0 / GAMMA)) if fraction > 0 else 0.0

    def set_percent(self, percent: float) -> float:
        if percent != percent or percent < 0 or percent > 100:
            raise ValueError("Brightness must be between 0 and 100")
        if percent > MAX_PERCENT:
            print(f"{percent:.0f} % exceeds the cap, using {MAX_PERCENT:.0f} %.")
            percent = MAX_PERCENT
        self._pca.set_fraction(LIGHT_CHANNEL, (percent / 100.0) ** GAMMA)
        return percent

    def fade(self, target: float, seconds: float) -> float:
        """Linear fade from the current brightness. Ctrl-C stops it where it is."""
        if seconds != seconds or seconds < 0:
            raise ValueError("Seconds must be 0 or more")
        if target != target or target < 0 or target > 100:
            raise ValueError("Brightness must be between 0 and 100")
        target = min(target, MAX_PERCENT)
        seconds = min(seconds, MAX_FADE_SECONDS)
        start = self.get_percent()
        steps = max(1, int(seconds / FADE_STEP_S))
        try:
            for i in range(1, steps + 1):
                self.set_percent(start + (target - start) * i / steps)
                time.sleep(seconds / steps)
        except KeyboardInterrupt:
            print(f"\nFade stopped at {self.get_percent():.0f} %.")
        return self.get_percent()

    def boot_animation(self, target=None, seconds=None) -> float:
        """Start from off, then raise the brightness in BOOT_STEP_PERCENT increments.
        The time between steps changes along the way (the 'speed ramp'), and the
        steps are scheduled against a clock so the total length stays accurate.
        Ctrl-C stops it where it is."""
        target = BOOT_TARGET_PERCENT if target is None else target
        seconds = BOOT_SECONDS if seconds is None else seconds
        if target != target or target < 0 or target > 100:
            raise ValueError("Brightness must be between 0 and 100")
        if seconds != seconds or seconds <= 0:
            raise ValueError("Seconds must be a positive number")
        target = min(target, MAX_PERCENT)
        seconds = min(seconds, MAX_FADE_SECONDS)

        steps = int(round(target / BOOT_STEP_PERCENT))
        self.set_percent(0.0)
        if steps <= 0:
            return 0.0

        # Relative speed at each step; the delay between steps is proportional to 1/speed.
        floor = max(0.01, min(1.0, BOOT_MIN_SPEED))
        weights = []
        for i in range(steps):
            x = (i + 0.5) / steps
            if BOOT_PROFILE == "ease_in":
                speed = floor + (1.0 - floor) * x
            else:
                speed = floor + (1.0 - floor) * math.sin(math.pi * x)
            weights.append(1.0 / speed)
        scale = seconds / sum(weights)

        start = time.monotonic()
        deadline = 0.0
        try:
            for i, w in enumerate(weights, start=1):
                deadline += w * scale
                self.set_percent(target if i == steps else round(i * BOOT_STEP_PERCENT, 3))
                delay = start + deadline - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
        except KeyboardInterrupt:
            print(f"\nAnimation stopped at {self.get_percent():.1f} %.")
        return self.get_percent()

    def status(self) -> str:
        p = self.get_percent()
        return f"Light (PCA9685 channel {LIGHT_CHANNEL}): {'off' if p < 0.05 else f'{p:.0f} %'}"

    def close(self) -> None:
        self._pca.close()


HELP = """Commands:
  <0-100>            set brightness in percent (e.g. 60)
  on / off           100 % / 0 %
  fade <pct> <sec>   fade to a brightness over a number of seconds
  boot [pct [sec]]   boot-up animation: from off, ramp up in 0.1 % steps with a speed ramp
  status
  help / quit        (quitting leaves the light as it is)"""


def run_command(light: Light, parts) -> bool:
    """Run one command. Returns False if the user asked to quit."""
    cmd = parts[0].lower()
    if cmd in ("quit", "exit", "q"):
        return False
    if cmd == "help":
        print(HELP)
    elif cmd == "status":
        print(light.status())
    elif cmd == "on" and len(parts) == 1:
        light.set_percent(100)
        print(light.status())
    elif cmd == "off" and len(parts) == 1:
        light.set_percent(0)
        print(light.status())
    elif cmd == "fade" and len(parts) == 3:
        light.fade(float(parts[1]), float(parts[2]))
        print(light.status())
    elif cmd == "boot" and len(parts) <= 3:
        light.boot_animation(float(parts[1]) if len(parts) > 1 else None,
                             float(parts[2]) if len(parts) > 2 else None)
        print(light.status())
    elif len(parts) == 1:
        try:
            value = float(cmd)
        except ValueError:
            print("Unrecognised command. Type 'help'.")
            return True
        light.set_percent(value)
        print(light.status())
    else:
        print("Unrecognised command. Type 'help'.")
    return True


def main() -> int:
    try:
        light = Light()
    except FileNotFoundError:
        print(f"I2C bus /dev/i2c-{I2C_BUS} not found. Enable I2C in raspi-config and reboot.")
        return 1
    except PermissionError:
        print("Permission denied on the I2C bus. Run with sudo, or add your user to the i2c group.")
        return 1
    except OSError as exc:
        print(f"No PCA9685 answered at 0x{PCA9685_ADDRESS:02X} ({exc}). Check wiring with: sudo i2cdetect -y 1")
        return 1

    try:
        if len(sys.argv) > 1:
            if not run_command(light, sys.argv[1:]):
                return 0
            return 0
        print(HELP)
        print(light.status())
        while True:
            try:
                line = input("light> ").strip()
            except EOFError:
                break
            if not line:
                continue
            try:
                if not run_command(light, line.split()):
                    break
            except ValueError as exc:
                print(f"Error: {exc}")
    except ValueError as exc:
        print(f"Error: {exc}")
        return 1
    except KeyboardInterrupt:
        print()
    finally:
        light.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
