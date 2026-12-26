#!/usr/bin/env python3
"""
Pump controller (ON/OFF only): PCA9685 channels 4, 5, 6 -> Adafruit DRV8871 -> pumps
=====================================================================================

  Channel 4 -> initial flow pump
  Channel 5 -> reuse pump
  Channel 6 -> waste pump

No PWM is used. "On" holds the channel permanently HIGH (the PCA9685 "full on"
bit) and "off" holds it permanently LOW ("full off" bit), so the pump gets the
full, steady supply voltage and full torque.

NO third-party Python packages: talks to the PCA9685 directly over /dev/i2c-1.

Wiring assumptions (one DRV8871 board per pump)
-----------------------------------------------
  PCA9685 channel signal pin -> DRV8871 IN1
  DRV8871 IN2                -> GND (tie it low; do NOT leave it floating)
  DRV8871 VM / GND           -> pump supply (6.5-45 V) and common ground
  DRV8871 OUT1 / OUT2        -> pump
  The ILIM resistor sets the DRV8871 current limit; make sure it suits your pump.
  A pump at full voltage may draw a high starting (stall) current.

  With only IN1 connected each pump runs ONE direction. This script never reverses.

Safety rules
------------
  * Only channels 4, 5 and 6 can be written. Channels 0 and 1 (fans) and 2 and 3
    are forbidden, and everything else is blocked by an allow-list.
  * Pumps fail OFF: on exit, Ctrl-C, SIGTERM or any error all three are stopped.
  * Each pump has a maximum continuous run time (protects against dry running or
    an overflow if you forget to stop it). The limit only works while this script
    is running; if the Pi crashes the PCA9685 holds its last output, so use
    `python3 pump_controller.py off` afterwards, and consider a hardware cutoff
    (float switch / timed relay) if an overflow would be a problem.

Shared chip note
----------------
  The PCA9685 is also used by fan_controller.py. This script only reprograms the
  chip if it is not already awake/configured; reprogramming briefly interrupts ALL
  outputs (including the fans). Keep PWM_FREQUENCY_HZ equal in both scripts.

Setup
-----
  sudo raspi-config -> Interface Options -> I2C -> enable
  sudo i2cdetect -y 1                                    # should show 40
  python3 pump_controller.py       (sudo only if you are not in the i2c group)
  python3 pump_controller.py off   (force all pumps off, e.g. after a crash)
"""

import atexit
import fcntl
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional

# ============================================================================
# CONFIGURATION
# ============================================================================
I2C_BUS = 1
PCA9685_ADDRESS = 0x40
PWM_FREQUENCY_HZ = 1000          # only used to wake/configure the chip; must match fan_controller.py

ALLOWED_CHANNELS = frozenset({4, 5, 6})
FORBIDDEN_CHANNELS = frozenset({0, 1, 2, 3})   # fans + old LPWM channels

LOOP_INTERVAL_S = 0.05


@dataclass(frozen=True)
class PumpConfig:
    name: str
    channel: int
    max_run_s: float = 120.0     # auto-stop after this long continuously on


PUMPS: List[PumpConfig] = [
    PumpConfig("initial", channel=4),
    PumpConfig("reuse",   channel=5),
    PumpConfig("waste",   channel=6),
]
# ============================================================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("pumps")

I2C_SLAVE = 0x0703
MODE1, MODE2, PRESCALE, LED0_ON_L = 0x00, 0x01, 0xFE, 0x06


def _validate_config() -> None:
    if ALLOWED_CHANNELS & FORBIDDEN_CHANNELS:
        raise ValueError("A channel cannot be both allowed and forbidden")
    names, chans = set(), set()
    for p in PUMPS:
        if p.channel in FORBIDDEN_CHANNELS or p.channel not in ALLOWED_CHANNELS:
            raise ValueError(f"Pump '{p.name}' uses forbidden/non-allowed channel {p.channel}")
        if p.name in names or p.channel in chans:
            raise ValueError("Duplicate pump name or channel")
        if p.max_run_s <= 0:
            raise ValueError(f"Pump '{p.name}': max_run_s must be positive")
        names.add(p.name)
        chans.add(p.channel)


class GuardedPCA9685:
    """Minimal PCA9685 driver that can only ever switch allow-listed channels fully on/off."""

    def __init__(self, bus: int, address: int, freq_hz: int) -> None:
        self._fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        fcntl.ioctl(self._fd, I2C_SLAVE, address)
        self._write(MODE2, 0x04)                      # totem-pole outputs
        self._ensure_awake(freq_hz)

    def _write(self, reg: int, *values: int) -> None:
        os.write(self._fd, bytes([reg, *values]))

    def _read(self, reg: int) -> int:
        os.write(self._fd, bytes([reg]))
        return os.read(self._fd, 1)[0]

    def _ensure_awake(self, freq_hz: int) -> None:
        prescale = max(3, min(255, int(round(25_000_000 / (4096 * freq_hz))) - 1))
        if self._read(PRESCALE) == prescale and (self._read(MODE1) & 0x30) == 0x20:
            return                                    # already configured: don't glitch other outputs
        log.info("Configuring PCA9685 (briefly interrupts all outputs).")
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

    def set_states(self, states: Dict[int, bool]) -> None:
        """Write {channel: on?}. Neighbouring channels go in one I2C transaction."""
        chans = sorted(states)
        for ch in chans:
            self._check(ch)
        run: List[int] = []
        for ch in chans:
            if run and ch != run[-1] + 1:
                self._write_run(run, states)
                run = []
            run.append(ch)
        if run:
            self._write_run(run, states)

    def _write_run(self, run: List[int], states: Dict[int, bool]) -> None:
        payload: List[int] = []
        for ch in run:
            on, off = (0x1000, 0) if states[ch] else (0, 0x1000)   # full ON / full OFF bit
            payload += [on & 0xFF, on >> 8, off & 0xFF, off >> 8]
        self._write(LED0_ON_L + 4 * run[0], *payload)

    def close(self) -> None:
        try:
            os.close(self._fd)
        except Exception:
            pass


class _PumpState:
    def __init__(self, cfg: PumpConfig) -> None:
        self.cfg = cfg
        self.on = False
        self.on_since: Optional[float] = None
        self.stop_at: Optional[float] = None       # for timed runs


class PumpController:
    def __init__(self) -> None:
        _validate_config()
        self._pca = GuardedPCA9685(I2C_BUS, PCA9685_ADDRESS, PWM_FREQUENCY_HZ)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._closed = False
        self._pumps: Dict[str, _PumpState] = {p.name: _PumpState(p) for p in PUMPS}
        self._write_outputs()                      # all pumps off at start
        self._thread = threading.Thread(target=self._run, name="pump-loop", daemon=True)
        self._thread.start()
        log.info("Pump controller ready (ON/OFF): %s",
                 ", ".join(f"{p.name}=ch{p.channel}" for p in PUMPS))

    # ---------------------------------------------------------------- API
    def turn_on(self, name: str, seconds: Optional[float] = None) -> Optional[float]:
        """Turn a pump on, optionally for a set time. Returns the run limit in seconds."""
        with self._lock:
            ps = self._get(name)
            if seconds is not None and (seconds != seconds or seconds <= 0):
                raise ValueError("Seconds must be a positive number")
            limit = ps.cfg.max_run_s
            if seconds is not None and seconds > limit:
                log.warning("%s: %.0f s exceeds max run time, using %.0f s.", name, seconds, limit)
                seconds = limit
            now = time.monotonic()
            if not ps.on:
                ps.on_since = now                  # max-run clock starts when it turns on
            ps.on = True
            ps.stop_at = now + seconds if seconds is not None else None
            self._write_outputs()
            return seconds

    def turn_off(self, name: Optional[str] = None) -> None:
        """Immediate stop of one pump, or all pumps if name is None."""
        with self._lock:
            for ps in ([self._get(name)] if name else self._pumps.values()):
                self._stop_pump(ps)
            self._write_outputs()

    def status(self) -> str:
        with self._lock:
            now = time.monotonic()
            lines = []
            for ps in self._pumps.values():
                if ps.on:
                    run = now - ps.on_since if ps.on_since else 0.0
                    extra = f", stops in {max(0.0, ps.stop_at - now):.0f} s" if ps.stop_at else ""
                    lines.append(f"  {ps.cfg.name:8s} (ch{ps.cfg.channel}): ON, running {run:.0f} s "
                                 f"(max {ps.cfg.max_run_s:.0f} s){extra}")
                else:
                    lines.append(f"  {ps.cfg.name:8s} (ch{ps.cfg.channel}): off")
            return "\n".join(lines)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)
        with self._lock:
            try:
                for ps in self._pumps.values():
                    self._stop_pump(ps)
                self._write_outputs()
            except Exception as exc:
                log.error("FAILED to switch pumps off cleanly: %s", exc)
        self._pca.close()
        log.info("All pumps off. Controller closed.")

    # ---------------------------------------------------------- internals
    def _get(self, name: str) -> _PumpState:
        ps = self._pumps.get(name.lower())
        if ps is None:
            raise KeyError(f"Unknown pump '{name}'. Valid: {', '.join(self._pumps)}")
        return ps

    @staticmethod
    def _stop_pump(ps: _PumpState) -> None:
        ps.on = False
        ps.on_since = None
        ps.stop_at = None

    def _write_outputs(self) -> None:
        self._pca.set_states({ps.cfg.channel: ps.on for ps in self._pumps.values()})

    def _run(self) -> None:
        while not self._stop.wait(LOOP_INTERVAL_S):
            now = time.monotonic()
            try:
                with self._lock:
                    changed = False
                    for ps in self._pumps.values():
                        if not ps.on or ps.on_since is None:
                            continue
                        if now - ps.on_since >= ps.cfg.max_run_s:
                            log.warning("%s hit its max run time (%.0f s): stopped.",
                                        ps.cfg.name, ps.cfg.max_run_s)
                            self._stop_pump(ps)
                            changed = True
                        elif ps.stop_at is not None and now >= ps.stop_at:
                            log.info("%s timed run finished.", ps.cfg.name)
                            self._stop_pump(ps)
                            changed = True
                    if changed:
                        self._write_outputs()
            except Exception as exc:
                log.error("Control loop error: %s. Stopping all pumps.", exc)
                try:
                    with self._lock:
                        for ps in self._pumps.values():
                            self._stop_pump(ps)
                        self._write_outputs()
                except Exception as exc2:
                    log.error("Could not stop pumps after error: %s", exc2)


HELP = """Commands:
  <pump> on|off          turn a pump on or off
  run <pump> <seconds>   run a pump for a set time, then stop automatically
  stop [pump|all]        immediate stop (one pump, or all)
  status
  help / quit
Pumps: initial (ch4), reuse (ch5), waste (ch6)"""


def _sigterm(_signum, _frame):
    raise SystemExit(0)


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1].lower() == "off":
        _validate_config()
        pca = GuardedPCA9685(I2C_BUS, PCA9685_ADDRESS, PWM_FREQUENCY_HZ)
        pca.set_states({p.channel: False for p in PUMPS})
        pca.close()
        print("All pumps off.")
        return 0

    pumps = PumpController()
    atexit.register(pumps.close)
    signal.signal(signal.SIGTERM, _sigterm)

    print(HELP)
    try:
        while True:
            try:
                line = input("pumps> ").strip().lower()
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
                    print(pumps.status())
                elif cmd == "stop":
                    pumps.turn_off(parts[1] if len(parts) > 1 and parts[1] != "all" else None)
                    print(pumps.status())
                elif cmd == "run" and len(parts) == 3:
                    secs = pumps.turn_on(parts[1], float(parts[2]))
                    print(f"{parts[1]} ON for {secs:.0f} s")
                elif len(parts) == 2 and cmd in {p.name for p in PUMPS} and parts[1] in ("on", "off"):
                    if parts[1] == "on":
                        pumps.turn_on(cmd)
                    else:
                        pumps.turn_off(cmd)
                    print(pumps.status())
                else:
                    print("Unrecognised command. Type 'help'.")
            except (ValueError, KeyError, PermissionError) as exc:
                print(f"Error: {exc}")
    except KeyboardInterrupt:
        print()
    finally:
        pumps.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
