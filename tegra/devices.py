"""Device objects.

Every actuator in the reactor is wrapped here.  The wrappers own all safety
behaviour - run-time limits, minimum off times, ramping, interlocks and the
Peltier duty-cycle governor - so the control engine and the manual dashboard
cannot bypass them: both go through these same objects.

Devices do not start threads.  ``tick(dt, now)`` is called by the engine loop,
which keeps the whole control path single-threaded and easy to reason about.
"""

import threading
import time
from typing import Callable, Dict, List, Optional

from .hal import Backend

Emit = Callable[[str, str, dict], None]


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


class Device:
    kind = "device"

    def __init__(self, key: str, label: str, backend: Backend, config: Dict,
                 emit: Optional[Emit] = None) -> None:
        self.key = key
        self.label = label
        self._backend = backend
        self._config = config
        self._emit = emit or (lambda *a, **k: None)
        self._lock = threading.RLock()
        self.fault: Optional[str] = None
        self.last_error: Optional[str] = None
        self.last_command_at: Optional[float] = None
        self.source = "init"              # who last commanded it
        self.runtime_total_s = 0.0
        self.cycles = 0

    def configure(self, config: Dict) -> None:
        self._config = config

    def _log(self, action: str, detail: dict) -> None:
        self._emit(self.key, action, detail)

    def tick(self, dt: float, now: float) -> None:
        pass

    def status(self) -> Dict:
        return {"key": self.key, "label": self.label, "kind": self.kind,
                "fault": self.fault, "last_error": self.last_error,
                "source": self.source, "runtime_total_s": round(self.runtime_total_s, 1),
                "cycles": self.cycles}

    def all_off(self) -> None:
        pass


# ===========================================================================
# On/off GPIO loads: humidifier, Peltier cooling fan, oxygen fan
# ===========================================================================
class GpioSwitch(Device):
    kind = "switch"

    def __init__(self, key: str, label: str, backend: Backend, config: Dict,
                 pin: int, active_high: bool = True, max_on_s: float = 0.0,
                 min_off_s: float = 0.0, emit: Optional[Emit] = None) -> None:
        super().__init__(key, label, backend, config, emit)
        self.pin = int(pin)
        self.active_high = bool(active_high)
        self.max_on_s = float(max_on_s)
        self.min_off_s = float(min_off_s)
        self.on = False
        self.on_since: Optional[float] = None
        # Treat start-up as "already off long enough", so a restart does not
        # make the operator wait out a minimum-off time that already passed.
        self.off_since: float = time.monotonic() - max(0.0, float(min_off_s))
        self.stop_at: Optional[float] = None
        self._write(False, source="init")

    def set_pin(self, pin: int, active_high: bool) -> None:
        with self._lock:
            if pin != self.pin or active_high != self.active_high:
                try:
                    self._backend.gpio_write(self.pin, not self.active_high)
                except Exception:                                   # noqa: BLE001
                    pass
                self.pin = int(pin)
                self.active_high = bool(active_high)
                self._write(self.on, source="reconfigure")

    def _write(self, on: bool, source: str) -> None:
        try:
            self._backend.gpio_write(self.pin, on if self.active_high else not on)
            self.last_error = None
        except Exception as exc:                                    # noqa: BLE001
            self.last_error = str(exc)
            self.fault = f"GPIO write failed: {exc}"
            return
        now = time.monotonic()
        if on and not self.on:
            self.on_since = now
            self.cycles += 1
        elif not on and self.on:
            if self.on_since:
                self.runtime_total_s += now - self.on_since
            self.on_since = None
            self.off_since = now
        self.on = on
        self.source = source
        self.last_command_at = time.time()

    def turn_on(self, seconds: Optional[float] = None, source: str = "manual") -> Dict:
        with self._lock:
            if self.fault:
                raise RuntimeError(f"{self.label} is faulted: {self.fault}")
            now = time.monotonic()
            if not self.on and self.min_off_s and (now - self.off_since) < self.min_off_s:
                wait = self.min_off_s - (now - self.off_since)
                raise RuntimeError(
                    f"{self.label} must stay off for another {wait:.0f} s")
            if seconds is not None and seconds <= 0:
                raise ValueError("Seconds must be positive")
            limit = self.max_on_s if self.max_on_s > 0 else None
            if seconds is not None and limit and seconds > limit:
                seconds = limit
            self._write(True, source)
            self.stop_at = now + seconds if seconds else None
            self._log("on", {"seconds": seconds, "source": source})
            return self.status()

    def turn_off(self, source: str = "manual") -> Dict:
        with self._lock:
            self.stop_at = None
            if self.on:
                self._write(False, source)
                self._log("off", {"source": source})
            return self.status()

    def set(self, on: bool, seconds: Optional[float] = None, source: str = "manual") -> Dict:
        return self.turn_on(seconds, source) if on else self.turn_off(source)

    def tick(self, dt: float, now: float) -> None:
        with self._lock:
            if not self.on:
                return
            if self.stop_at is not None and now >= self.stop_at:
                self._write(False, "timer")
                self.stop_at = None
                self._log("off", {"source": "timer"})
                return
            if self.max_on_s > 0 and self.on_since and (now - self.on_since) >= self.max_on_s:
                self._write(False, "max-run-limit")
                self.stop_at = None
                self._log("off", {"source": "max-run-limit",
                                  "max_on_s": self.max_on_s})

    def status(self) -> Dict:
        base = super().status()
        now = time.monotonic()
        base.update({
            "pin": self.pin, "active_high": self.active_high, "on": self.on,
            "on_for_s": round(now - self.on_since, 1) if self.on_since else 0.0,
            "stops_in_s": round(self.stop_at - now, 1) if self.stop_at else None,
            "max_on_s": self.max_on_s, "min_off_s": self.min_off_s,
            "off_for_s": round(now - self.off_since, 1) if not self.on else 0.0,
        })
        return base

    def all_off(self) -> None:
        with self._lock:
            self.stop_at = None
            self._write(False, "all-off")


# ===========================================================================
# Pumps: PCA9685 full-on / full-off through a DRV8871
# ===========================================================================
class Pump(Device):
    kind = "pump"

    def __init__(self, key: str, label: str, backend: Backend, config: Dict,
                 channel: int, max_run_s: float, flow_oz_per_min: float,
                 emit: Optional[Emit] = None) -> None:
        super().__init__(key, label, backend, config, emit)
        self.channel = int(channel)
        self.max_run_s = float(max_run_s)
        self.flow_oz_per_min = float(flow_oz_per_min)
        self.on = False
        self.on_since: Optional[float] = None
        self.stop_at: Optional[float] = None
        self.target_oz: Optional[float] = None
        self.dispensed_oz_total = 0.0
        self.last_dispense: Optional[Dict] = None
        self._write(False, "init")

    def reconfigure(self, channel: int, max_run_s: float, flow: float) -> None:
        with self._lock:
            if channel != self.channel:
                try:
                    self._backend.pca_set_fraction(self.channel, 0.0)
                except Exception:                                   # noqa: BLE001
                    pass
                self.channel = int(channel)
            self.max_run_s = float(max_run_s)
            self.flow_oz_per_min = float(flow)

    def _write(self, on: bool, source: str) -> None:
        try:
            self._backend.pca_set_fraction(self.channel, 1.0 if on else 0.0)
            self.last_error = None
        except Exception as exc:                                    # noqa: BLE001
            self.last_error = str(exc)
            self.fault = f"PCA9685 write failed: {exc}"
            return
        now = time.monotonic()
        if on and not self.on:
            self.on_since = now
            self.cycles += 1
        elif not on and self.on and self.on_since:
            elapsed = now - self.on_since
            self.runtime_total_s += elapsed
            self.dispensed_oz_total += elapsed / 60.0 * self.flow_oz_per_min
            self.last_dispense = {
                "at": time.time(), "seconds": round(elapsed, 2),
                "oz": round(elapsed / 60.0 * self.flow_oz_per_min, 3),
                "source": self.source,
            }
            self.on_since = None
        self.on = on
        self.source = source
        self.last_command_at = time.time()

    def run_for(self, seconds: Optional[float] = None, source: str = "manual") -> Dict:
        with self._lock:
            if self.fault:
                raise RuntimeError(f"{self.label} is faulted: {self.fault}")
            if seconds is not None and (seconds != seconds or seconds <= 0):
                raise ValueError("Seconds must be a positive number")
            if seconds is not None and seconds > self.max_run_s:
                seconds = self.max_run_s
            now = time.monotonic()
            self._write(True, source)
            self.stop_at = now + seconds if seconds is not None else None
            self.target_oz = (seconds / 60.0 * self.flow_oz_per_min
                              if seconds is not None else None)
            self._log("on", {"seconds": seconds, "source": source})
            return self.status()

    def dispense_oz(self, ounces: float, source: str = "manual") -> Dict:
        if ounces <= 0:
            raise ValueError("Ounces must be positive")
        if self.flow_oz_per_min <= 0:
            raise ValueError(f"{self.label}: flow rate is not configured")
        seconds = ounces / self.flow_oz_per_min * 60.0
        if seconds > self.max_run_s:
            raise ValueError(
                f"{ounces:.2f} oz needs {seconds:.0f} s, over the {self.max_run_s:.0f} s "
                f"run limit for {self.label}. Raise the limit or split the dose.")
        result = self.run_for(seconds, source)
        result["requested_oz"] = ounces
        return result

    def turn_off(self, source: str = "manual") -> Dict:
        with self._lock:
            self.stop_at = None
            self.target_oz = None
            if self.on:
                self._write(False, source)
                self._log("off", {"source": source})
            return self.status()

    def tick(self, dt: float, now: float) -> None:
        with self._lock:
            if not self.on or self.on_since is None:
                return
            if (now - self.on_since) >= self.max_run_s:
                self._write(False, "max-run-limit")
                self.stop_at = None
                self._log("off", {"source": "max-run-limit",
                                  "max_run_s": self.max_run_s})
            elif self.stop_at is not None and now >= self.stop_at:
                self._write(False, "timer")
                self.stop_at = None
                self._log("off", {"source": "timer"})

    def status(self) -> Dict:
        base = super().status()
        now = time.monotonic()
        running = now - self.on_since if self.on_since else 0.0
        base.update({
            "channel": self.channel, "on": self.on,
            "on_for_s": round(running, 1),
            "stops_in_s": round(self.stop_at - now, 1) if self.stop_at else None,
            "max_run_s": self.max_run_s,
            "flow_oz_per_min": self.flow_oz_per_min,
            "dispensing_oz": round(running / 60.0 * self.flow_oz_per_min, 3),
            "target_oz": self.target_oz,
            "dispensed_oz_total": round(self.dispensed_oz_total, 3),
            "last_dispense": self.last_dispense,
        })
        return base

    def all_off(self) -> None:
        with self._lock:
            self.stop_at = None
            self._write(False, "all-off")


# ===========================================================================
# Circulation fans on the PCA9685 (always driven as a pair)
# ===========================================================================
class FanPair(Device):
    kind = "fans"

    def __init__(self, backend: Backend, config: Dict, channels: List[int],
                 emit: Optional[Emit] = None) -> None:
        super().__init__("circulation_fans", "Circulation fans", backend, config, emit)
        self.channels = [int(c) for c in channels]
        self.percent = 0.0
        self.mode = "manual"
        self.kick_until: Optional[float] = None
        self._pending = 0.0
        self._on_since: Optional[float] = None
        self._write(0.0, "init")

    def _env(self) -> Dict:
        return self._config.get("environment", {}).get("circulation_fans", {})

    def reconfigure(self, channels: List[int]) -> None:
        with self._lock:
            new = [int(c) for c in channels]
            if new != self.channels:
                try:
                    self._backend.pca_set_group(self.channels, 0.0)
                except Exception:                                   # noqa: BLE001
                    pass
                self.channels = new
                self._write(self.percent, "reconfigure")

    def _write(self, percent: float, source: str) -> None:
        try:
            self._backend.pca_set_group(self.channels, percent / 100.0)
            self.last_error = None
        except Exception as exc:                                    # noqa: BLE001
            self.last_error = str(exc)
            self.fault = f"PCA9685 write failed: {exc}"
            return
        now = time.monotonic()
        if percent > 0 and self.percent == 0:
            self._on_since = now
            self.cycles += 1
        elif percent == 0 and self.percent > 0 and self._on_since:
            self.runtime_total_s += now - self._on_since
            self._on_since = None
        self.percent = percent
        self.source = source
        self.last_command_at = time.time()

    def set_percent(self, percent: float, source: str = "manual",
                    allow_kick: bool = True) -> Dict:
        with self._lock:
            percent = _clamp(percent, 0.0, 100.0)
            env = self._env()
            minimum = float(env.get("min_percent", 30.0))
            if 0 < percent < minimum:
                percent = minimum
            kick = float(env.get("kick_start_percent", 100.0))
            kick_s = float(env.get("kick_start_s", 0.6))
            if (allow_kick and percent > 0 and self.percent == 0
                    and percent < kick and kick_s > 0):
                self._write(kick, f"{source}:kick")
                self.kick_until = time.monotonic() + kick_s
                self._pending = percent
                self._log("kick_start", {"to_percent": percent, "source": source})
                return self.status()
            self.kick_until = None
            self._write(percent, source)
            self._log("set", {"percent": percent, "source": source})
            return self.status()

    def tick(self, dt: float, now: float) -> None:
        with self._lock:
            if self.kick_until is not None and now >= self.kick_until:
                target = getattr(self, "_pending", 0.0)
                self.kick_until = None
                self._write(target, self.source.split(":")[0])

    def status(self) -> Dict:
        base = super().status()
        base.update({
            "channels": self.channels, "percent": round(self.percent, 1),
            "on": self.percent > 0, "mode": self.mode,
            "kick_active": self.kick_until is not None,
            "on_for_s": round(time.monotonic() - self._on_since, 1) if self._on_since else 0.0,
        })
        return base

    def all_off(self) -> None:
        with self._lock:
            self.kick_until = None
            self._write(0.0, "all-off")


# ===========================================================================
# Light on PCA9685 channel 15
# ===========================================================================
class Light(Device):
    kind = "light"

    def __init__(self, backend: Backend, config: Dict, channel: int,
                 emit: Optional[Emit] = None) -> None:
        super().__init__("light", "Grow light", backend, config, emit)
        self.channel = int(channel)
        self.percent = 0.0
        self.fade_to: Optional[float] = None
        self.fade_rate: float = 0.0
        self._on_since: Optional[float] = None
        self._write(0.0, "init")

    def _cfg(self) -> Dict:
        return self._config.get("environment", {}).get("light", {})

    def reconfigure(self, channel: int) -> None:
        with self._lock:
            if channel != self.channel:
                try:
                    self._backend.pca_set_fraction(self.channel, 0.0)
                except Exception:                                   # noqa: BLE001
                    pass
                self.channel = int(channel)
                self._write(self.percent, "reconfigure")

    def _write(self, percent: float, source: str) -> None:
        cfg = self._cfg()
        gamma = float(cfg.get("gamma", 1.0)) or 1.0
        percent = _clamp(percent, 0.0, float(cfg.get("max_percent", 100.0)))
        try:
            self._backend.pca_set_fraction(self.channel, (percent / 100.0) ** gamma)
            self.last_error = None
        except Exception as exc:                                    # noqa: BLE001
            self.last_error = str(exc)
            self.fault = f"PCA9685 write failed: {exc}"
            return
        now = time.monotonic()
        if percent > 0 and self.percent == 0:
            self._on_since = now
            self.cycles += 1
        elif percent == 0 and self.percent > 0 and self._on_since:
            self.runtime_total_s += now - self._on_since
            self._on_since = None
        self.percent = percent
        self.source = source
        self.last_command_at = time.time()

    def set_percent(self, percent: float, source: str = "manual") -> Dict:
        with self._lock:
            self.fade_to = None
            self._write(percent, source)
            self._log("set", {"percent": self.percent, "source": source})
            return self.status()

    def fade(self, target: float, seconds: float, source: str = "manual") -> Dict:
        with self._lock:
            target = _clamp(target, 0.0, float(self._cfg().get("max_percent", 100.0)))
            seconds = max(0.0, float(seconds))
            if seconds <= 0:
                return self.set_percent(target, source)
            self.fade_to = target
            self.fade_rate = abs(target - self.percent) / seconds
            self.source = source
            self._log("fade", {"target": target, "seconds": seconds, "source": source})
            return self.status()

    def tick(self, dt: float, now: float) -> None:
        with self._lock:
            if self.fade_to is None:
                return
            step = self.fade_rate * dt
            if abs(self.fade_to - self.percent) <= step:
                self._write(self.fade_to, self.source)
                self.fade_to = None
            else:
                self._write(self.percent + (step if self.fade_to > self.percent else -step),
                            self.source)

    def status(self) -> Dict:
        base = super().status()
        base.update({
            "channel": self.channel, "percent": round(self.percent, 1),
            "on": self.percent > 0.05, "fading_to": self.fade_to,
            "on_for_s": round(time.monotonic() - self._on_since, 1) if self._on_since else 0.0,
        })
        return base

    def all_off(self) -> None:
        with self._lock:
            self.fade_to = None
            self._write(0.0, "all-off")


# ===========================================================================
# Peltier: direction interlock, ramp, dwell and the duty-cycle governor
# ===========================================================================
class DutyGovernor:
    """Hard duty-cycle limiter.

    The mandated profile: at most ``stage1_percent`` for ``stage1_seconds``,
    then at most ``stage2_percent`` for ``stage2_seconds``, then OFF for
    ``cooldown_seconds``.  The clock starts the moment output begins and keeps
    running while the output is on; stopping early does not shorten the
    cooldown, so the limiter can never be reset by toggling.
    """

    IDLE, STAGE1, STAGE2, COOLDOWN = "idle", "stage1", "stage2", "cooldown"

    def __init__(self, cfg: Dict) -> None:
        self.configure(cfg)
        self.state = self.IDLE
        self.state_since = time.monotonic()
        self.cycle_started: Optional[float] = None
        self.on_time_s = 0.0
        self.cooldown_until: Optional[float] = None
        self.last_reason = ""
        self._last_update: Optional[float] = None

    def configure(self, cfg: Dict) -> None:
        # The profile is the operator's, set from the dashboard; only the
        # limits of the machine itself are imposed here.
        def pct(key, fallback):
            return max(0.0, min(100.0, float(cfg.get(key, fallback))))

        def secs(key, fallback, floor=0.1):
            return max(floor, float(cfg.get(key, fallback)))

        self.stage1_percent = pct("stage1_percent", 75.0)
        self.stage1_seconds = secs("stage1_seconds", 10.0)
        self.stage2_percent = pct("stage2_percent", 50.0)
        self.stage2_seconds = secs("stage2_seconds", 20.0)
        self.cooldown_seconds = secs("cooldown_seconds", 300.0, floor=0.0)

    # -------------------------------------------------------------- query
    def allowed_percent(self, now: float) -> float:
        if self.state == self.COOLDOWN:
            return 0.0
        if self.state == self.STAGE2:
            return self.stage2_percent
        return self.stage1_percent

    def cooldown_remaining(self, now: float) -> float:
        if self.state != self.COOLDOWN or self.cooldown_until is None:
            return 0.0
        return max(0.0, self.cooldown_until - now)

    def stage_remaining(self, now: float) -> float:
        if self.state == self.STAGE1:
            return max(0.0, self.stage1_seconds - self.on_time_s)
        if self.state == self.STAGE2:
            return max(0.0, self.stage1_seconds + self.stage2_seconds - self.on_time_s)
        if self.state == self.COOLDOWN:
            return self.cooldown_remaining(now)
        return 0.0

    # ------------------------------------------------------------- update
    def update(self, now: float, dt: float, output_on: bool) -> None:
        # The governor measures real elapsed time, never the caller's clamped
        # dt: a starved or suspended process must not under-count on-time.
        if self._last_update is not None:
            dt = max(0.0, now - self._last_update)
        self._last_update = now
        if self.state == self.COOLDOWN:
            if self.cooldown_until is not None and now >= self.cooldown_until:
                self.state = self.IDLE
                self.state_since = now
                self.on_time_s = 0.0
                self.cycle_started = None
                self.cooldown_until = None
                self.last_reason = "cooldown finished"
            return

        if output_on:
            if self.state == self.IDLE:
                self.state = self.STAGE1
                self.state_since = now
                self.cycle_started = now
                self.on_time_s = 0.0
                self.last_reason = "stage 1 started"
            self.on_time_s += dt
            if self.state == self.STAGE1 and self.on_time_s >= self.stage1_seconds:
                self.state = self.STAGE2
                self.state_since = now
                self.last_reason = (f"stage 1 limit reached "
                                    f"({self.stage1_seconds:g} s at {self.stage1_percent:g} %)")
            if (self.state == self.STAGE2
                    and self.on_time_s >= self.stage1_seconds + self.stage2_seconds):
                self.enter_cooldown(now, "stage 2 limit reached: mandatory cooldown")
        else:
            # The output stopped mid-cycle: still require the full cooldown.
            if self.state in (self.STAGE1, self.STAGE2):
                self.enter_cooldown(now, "output stopped mid-cycle: cooldown enforced")

    def enter_cooldown(self, now: float, reason: str) -> None:
        self.state = self.COOLDOWN
        self.state_since = now
        self.cooldown_until = now + self.cooldown_seconds
        self.last_reason = reason

    def status(self, now: float) -> Dict:
        return {
            "state": self.state,
            "allowed_percent": round(self.allowed_percent(now), 1),
            "stage_remaining_s": round(self.stage_remaining(now), 1),
            "cooldown_remaining_s": round(self.cooldown_remaining(now), 1),
            "on_time_s": round(self.on_time_s, 2),
            "reason": self.last_reason,
            "profile": {
                "stage1_percent": self.stage1_percent,
                "stage1_seconds": self.stage1_seconds,
                "stage2_percent": self.stage2_percent,
                "stage2_seconds": self.stage2_seconds,
                "cooldown_seconds": self.cooldown_seconds,
            },
        }


class Peltier(Device):
    kind = "peltier"
    HW_PWM_CHANNEL = {12: 0, 18: 0, 13: 1, 19: 1}

    def __init__(self, backend: Backend, config: Dict,
                 emit: Optional[Emit] = None) -> None:
        super().__init__("peltier", "Peltier assembly", backend, config, emit)
        cfg = self._cfg()
        self.governor = DutyGovernor(cfg.get("duty_cycle", {}))
        self.command_direction: Optional[str] = None
        self.command_percent = 0.0
        self.active_direction: Optional[str] = None
        self.duty = 0.0
        self.pwm_side: Optional[str] = None
        self.last_direction: Optional[str] = None
        self.zero_since = time.monotonic()
        self.module_enabled: Dict[int, bool] = {
            int(m["number"]): bool(m.get("enabled", True)) for m in cfg.get("modules", [])}
        self.module_driver: Dict[int, bool] = {n: False for n in self.module_enabled}
        self.heatsink_temps: Dict[str, Optional[float]] = {}
        self._duty_since: Optional[float] = None
        self._temp_failures: Dict[str, int] = {}
        self._force_off("init")

    # ------------------------------------------------------------- config
    def _cfg(self) -> Dict:
        return self._config.get("hardware", {}).get("peltier", {})

    def configure(self, config: Dict) -> None:
        super().configure(config)
        cfg = self._cfg()
        self.governor.configure(cfg.get("duty_cycle", {}))
        for module in cfg.get("modules", []):
            number = int(module["number"])
            self.module_enabled.setdefault(number, bool(module.get("enabled", True)))
            self.module_driver.setdefault(number, False)

    @property
    def max_duty(self) -> float:
        cfg = self._cfg()
        supply = float(cfg.get("supply_voltage_v", 12.0)) or 12.0
        voltage_cap = 100.0 * 12.0 / supply
        requested = max(0.0, min(100.0, float(cfg.get("abs_max_duty_percent", 75.0))))
        return min(requested, voltage_cap)

    def _side_pins(self, side: str) -> List[int]:
        cfg = self._cfg()
        pins = cfg.get("rpwm_pins" if side == "RPWM" else "lpwm_pins", [])
        return [int(p) for p in pins]

    def _dir_to_side(self, direction: str) -> str:
        cold_uses = self._cfg().get("cold_uses", "RPWM")
        hot_side = "LPWM" if cold_uses == "RPWM" else "RPWM"
        return cold_uses if direction == "cold" else hot_side

    # ----------------------------------------------------------- hardware
    def _force_low(self, side: str) -> None:
        pins = self._side_pins(side)
        if not pins:
            return
        try:
            self._backend.pwm_disable(self.HW_PWM_CHANNEL.get(pins[0], 0))
        except Exception as exc:                                    # noqa: BLE001
            self.last_error = str(exc)
        for pin in pins:
            try:
                self._backend.gpio_write(pin, False)
            except Exception as exc:                                # noqa: BLE001
                self.last_error = str(exc)

    def _drive(self, direction: Optional[str], duty_percent: float) -> None:
        """Both sides go low before the wanted side starts (hard interlock)."""
        side = self._dir_to_side(direction) if direction else None
        if side != self.pwm_side:
            self._force_low("RPWM")
            self._force_low("LPWM")
            self.pwm_side = None
            if side is not None:
                pins = self._side_pins(side)
                channel = self.HW_PWM_CHANNEL.get(pins[0], 0)
                self._backend.pwm_setup(channel, int(self._cfg().get("pwm_frequency_hz", 25000)))
                for pin in pins:
                    self._backend.gpio_pwm_function(pin)
                self.pwm_side = side
        if side is not None:
            pins = self._side_pins(side)
            self._backend.pwm_duty(self.HW_PWM_CHANNEL.get(pins[0], 0),
                                   min(duty_percent, self.max_duty))

    def _set_driver(self, number: int, on: bool) -> None:
        module = next((m for m in self._cfg().get("modules", [])
                       if int(m["number"]) == number), None)
        if module is None:
            return
        for pin in (int(module.get("r_en_pin", 0)), int(module.get("l_en_pin", 0))):
            try:
                self._backend.gpio_write(pin, on)
            except Exception as exc:                                # noqa: BLE001
                self.last_error = str(exc)
        self.module_driver[number] = on

    def _force_off(self, source: str) -> None:
        self.command_direction, self.command_percent = None, 0.0
        try:
            self._drive(None, 0.0)
        except Exception as exc:                                    # noqa: BLE001
            self.last_error = str(exc)
        for number in list(self.module_driver):
            try:
                self._set_driver(number, False)
            except Exception as exc:                                # noqa: BLE001
                self.last_error = str(exc)
        if self.active_direction is not None:
            self.last_direction = self.active_direction
            self.zero_since = time.monotonic()
        self.active_direction = None
        self.duty = 0.0
        self.source = source

    # ---------------------------------------------------------------- API
    def set_output(self, direction: str, percent: float, source: str = "manual") -> Dict:
        with self._lock:
            if self.fault:
                raise RuntimeError(f"Fault latched: {self.fault}. Reset it first.")
            if direction not in ("cold", "hot"):
                raise ValueError("Direction must be 'cold' or 'hot'")
            percent = float(percent)
            if percent != percent or percent < 0:
                raise ValueError("Percent must be zero or more")
            now = time.monotonic()
            if percent > 0 and self.governor.state == DutyGovernor.COOLDOWN:
                raise RuntimeError(
                    f"Duty-cycle cooldown active: {self.governor.cooldown_remaining(now):.0f} s left")
            ceiling = min(self.max_duty, self.governor.allowed_percent(now))
            clamped = min(percent, ceiling)
            if percent == 0:
                self.command_direction, self.command_percent = None, 0.0
            else:
                self.command_direction, self.command_percent = direction, clamped
            self.source = source
            self._log("set_output", {"direction": direction, "requested": percent,
                                     "applied": clamped, "source": source,
                                     "governor": self.governor.state})
            return {"applied_percent": clamped, "requested_percent": percent,
                    "ceiling_percent": ceiling, **self.status()}

    def off(self, source: str = "manual") -> Dict:
        with self._lock:
            self.command_direction, self.command_percent = None, 0.0
            self.source = source
            self._log("off", {"source": source})
            return self.status()

    def set_module(self, number: int, enabled: bool, source: str = "manual") -> Dict:
        with self._lock:
            number = int(number)
            if number not in self.module_enabled:
                raise KeyError(f"Unknown Peltier module {number}")
            if enabled and self.active_direction is not None:
                raise RuntimeError("Turn the output off before re-enabling a module")
            self.module_enabled[number] = bool(enabled)
            if not enabled:
                self._set_driver(number, False)
            self._log("set_module", {"module": number, "enabled": enabled, "source": source})
            return self.status()

    def emergency_stop(self, reason: str) -> Dict:
        with self._lock:
            if self.fault is None:
                self.fault = reason
            self._force_off("emergency-stop")
            self.governor.enter_cooldown(time.monotonic(), f"emergency stop: {reason}")
            self._log("emergency_stop", {"reason": reason})
            return self.status()

    def reset_fault(self) -> Dict:
        with self._lock:
            self._log("reset_fault", {"was": self.fault})
            self.fault = None
            self._temp_failures.clear()
            return self.status()

    def update_heatsink_temps(self, temps: Dict[str, Optional[float]]) -> None:
        with self._lock:
            cfg = self._config.get("sensors", {}).get("ds18b20", {})
            max_temp = float(cfg.get("max_temp_c", 60.0))
            max_failures = int(cfg.get("max_read_failures", 3))
            for sensor_id, value in temps.items():
                self.heatsink_temps[sensor_id] = value
                if value is None:
                    self._temp_failures[sensor_id] = self._temp_failures.get(sensor_id, 0) + 1
                    if self._temp_failures[sensor_id] >= max_failures:
                        self.emergency_stop(f"Heatsink sensor {sensor_id} unreadable")
                        return
                    continue
                self._temp_failures[sensor_id] = 0
                if value >= max_temp:
                    self.emergency_stop(
                        f"Heatsink {sensor_id} at {value:.1f} C (limit {max_temp:.0f} C)")
                    return

    # --------------------------------------------------------------- tick
    def tick(self, dt: float, now: float) -> None:
        with self._lock:
            cfg = self._cfg()
            self.governor.update(now, dt, self.duty > 0.0)

            if self.fault or self.governor.state == DutyGovernor.COOLDOWN:
                if self.duty > 0 or self.active_direction is not None:
                    self._force_off("governor" if not self.fault else "fault")
                return

            want_dir = self.command_direction
            want_pct = min(self.command_percent,
                           self.max_duty, self.governor.allowed_percent(now))

            if self.active_direction is None:
                if not want_dir or want_pct <= 0:
                    return
                if not any(self.module_enabled.values()):
                    return
                dwell = float(cfg.get("direction_dwell_s", 15.0))
                if (self.last_direction not in (None, want_dir)
                        and now - self.zero_since < dwell):
                    return
                self.active_direction = want_dir
                self.duty = 0.0
                try:
                    self._drive(want_dir, 0.0)
                except Exception as exc:                            # noqa: BLE001
                    self.emergency_stop(f"PWM start failed: {exc}")
                    return
                for number, enabled in self.module_enabled.items():
                    if enabled:
                        self._set_driver(number, True)

            desired = want_pct if want_dir == self.active_direction else 0.0
            step = float(cfg.get("ramp_rate_pct_per_s", 10.0)) * dt
            if self.duty < desired:
                self.duty = min(desired, self.duty + step)
            elif self.duty > desired:
                self.duty = max(desired, self.duty - step)

            if self.duty > 0 and self._duty_since is None:
                self._duty_since = now
                self.cycles += 1
            elif self.duty <= 0 and self._duty_since is not None:
                self.runtime_total_s += now - self._duty_since
                self._duty_since = None

            try:
                if desired == 0.0 and self.duty < 0.05:
                    self._drive(None, 0.0)
                    for number in list(self.module_driver):
                        self._set_driver(number, False)
                    self.last_direction = self.active_direction
                    self.zero_since = now
                    self.active_direction = None
                    self.duty = 0.0
                else:
                    self._drive(self.active_direction, self.duty)
            except Exception as exc:                                # noqa: BLE001
                self.emergency_stop(f"PWM write failed: {exc}")

    def status(self) -> Dict:
        base = super().status()
        now = time.monotonic()
        if self._duty_since is not None:
            base["runtime_total_s"] = round(
                self.runtime_total_s + (now - self._duty_since), 1)
        cfg = self._cfg()
        dwell = float(cfg.get("direction_dwell_s", 15.0))
        dwell_left = 0.0
        if (self.active_direction is None and self.command_direction
                and self.last_direction not in (None, self.command_direction)):
            dwell_left = max(0.0, dwell - (now - self.zero_since))
        base.update({
            "command_direction": self.command_direction,
            "command_percent": round(self.command_percent, 1),
            "direction": self.active_direction,
            "duty_percent": round(self.duty, 1),
            "on": self.duty > 0,
            "approx_volts": round(float(cfg.get("supply_voltage_v", 12.0))
                                  * self.duty / 100.0, 2),
            "max_duty_percent": round(self.max_duty, 1),
            "pwm_side": self.pwm_side,
            "dwell_remaining_s": round(dwell_left, 1),
            "modules": [{"number": n, "enabled": self.module_enabled.get(n, False),
                         "driver_on": self.module_driver.get(n, False)}
                        for n in sorted(self.module_enabled)],
            "heatsink_temps": {k: (round(v, 2) if v is not None else None)
                               for k, v in self.heatsink_temps.items()},
            "governor": self.governor.status(now),
        })
        return base

    def all_off(self) -> None:
        with self._lock:
            self._force_off("all-off")
