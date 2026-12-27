"""The control engine.

One background thread owns the whole control path:

    poll sensors -> safety checks -> automatic control -> device ticks -> log

``mode`` decides who may command the actuators:

    "auto"   - the engine applies the environment set points and schedules
    "manual" - the engine applies safety only; the manual dashboard drives

Safety (Peltier duty governor and over-temperature, pump run limits,
humidifier limits, fail-safe on shutdown) is enforced in every mode.
"""

import json
import os
import threading
import sys
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from . import hal, paths
from .config import ConfigStore
from .datalog import DataLogger
from .devices import FanPair, GpioSwitch, Light, Peltier, Pump
from .sensors import SensorHub

LOOP_INTERVAL_S = 0.1


def _parse_hhmm(text: str, default_minutes: int) -> int:
    try:
        hours, minutes = str(text).split(":")
        return (int(hours) % 24) * 60 + int(minutes) % 60
    except Exception:                                               # noqa: BLE001
        return default_minutes


class Engine:
    def __init__(self, config: ConfigStore, force_backend: Optional[str] = None) -> None:
        paths.ensure_dirs()
        self.config = config
        self.logger = DataLogger(config)
        self.backend = hal.detect_backend(config.data, force_backend)
        self.sensors = SensorHub(self.backend, config.data, emit=self.logger.event)

        hw = config.data["hardware"]
        channels = hw["channels"]
        gpio = hw["gpio"]
        rates = config.get("dosing.flow_rates_oz_per_min", {})
        emit = self.logger.event

        self.peltier = Peltier(self.backend, config.data, emit)
        self.fans = FanPair(self.backend, config.data,
                            [channels["fan_a"], channels["fan_b"]], emit)
        self.light = Light(self.backend, config.data, channels["light"], emit)
        self.humidifier = GpioSwitch(
            "humidifier", "Humidifier", self.backend, config.data,
            gpio["humidifier"], hw.get("humidifier_active_high", True),
            max_on_s=float(config.get("environment.humidity.humidifier_max_on_s", 120.0)),
            min_off_s=float(config.get("environment.humidity.humidifier_min_off_s", 60.0)),
            emit=emit)
        self.peltier_fan = GpioSwitch(
            "peltier_fan", "Peltier cooling fan", self.backend, config.data,
            gpio["peltier_fan"], hw.get("peltier_fan_active_high", True), emit=emit)
        self.oxygen_fan = GpioSwitch(
            "oxygen_fan", "Oxygen fan", self.backend, config.data,
            gpio["oxygen_fan"], hw.get("oxygen_fan_active_high", True), emit=emit)
        self.pumps: Dict[str, Pump] = {
            name: Pump(f"pump_{name}", f"{name.capitalize()} pump", self.backend,
                       config.data, channels[f"pump_{name}"],
                       float(hw["pumps"][name]["max_run_s"]),
                       float(rates.get(name, 2.0)), emit)
            for name in ("initial", "reuse", "waste")
        }

        self.devices: Dict[str, object] = {
            "peltier": self.peltier, "circulation_fans": self.fans, "light": self.light,
            "humidifier": self.humidifier, "peltier_fan": self.peltier_fan,
            "oxygen_fan": self.oxygen_fan,
            **{f"pump_{n}": p for n, p in self.pumps.items()},
        }

        self.mode = "auto"
        self.estop = False
        self.estop_reason: Optional[str] = None
        self.started_at = time.time()
        self.loop_count = 0
        self.loop_error: Optional[str] = None
        self.last_loop_ms = 0.0
        self.notices: List[Dict] = []

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # control state
        self._oxygen_phase_since = time.monotonic()
        self._oxygen_on = False
        self._last_prune = 0.0
        self.control_notes: Dict[str, str] = {}
        self.run_state = self._load_run_state()
        config.on_change(self._on_config_change)

    # ====================================================== run bookkeeping
    @property
    def cycle_active(self) -> bool:
        return bool(self.run_state.get("cycle_active", False))

    def _load_run_state(self) -> Dict:
        default = {"dumps": [], "doses": {}, "cycle_active": False,
                   "run_started_at": self.config.get("general.run_started_at")}
        try:
            with open(paths.RUN_STATE_FILE, encoding="utf-8") as handle:
                data = json.load(handle)
            default.update(data or {})
        except (OSError, ValueError):
            pass
        return default

    def _save_run_state(self) -> None:
        try:
            paths.ensure_dirs()
            tmp = paths.RUN_STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.run_state, handle, indent=2)
            os.replace(tmp, paths.RUN_STATE_FILE)
        except OSError:
            pass

    def start_run(self) -> Dict:
        """Start a brand-new run: the day counter and dose history reset."""
        now = datetime.now().isoformat(timespec="seconds")
        self.config.set_path("general.run_started_at", now)
        with self._lock:
            self.run_state = {"dumps": [], "doses": {}, "run_started_at": now,
                              "cycle_active": self.cycle_active}
            self._save_run_state()
        self.logger.event("engine", "run_started", {"at": now})
        self.notice("info", f"Run started at {now}")
        return {"run_started_at": now}

    # ------------------------------------------------------------- cycle
    def start_cycle(self, fresh: bool = True) -> Dict:
        """Hand the reactor to the engine.

        ``fresh`` starts a new run (day 0, cleared history); otherwise the
        existing run clock is kept, so a paused cycle resumes where it was.
        """
        if self.estop:
            raise RuntimeError("Clear the emergency stop before starting a cycle")
        if fresh or not self.run_state.get("run_started_at"):
            self.start_run()
        with self._lock:
            self.run_state["cycle_active"] = True
            self._save_run_state()
            self.mode = "auto"
            self._oxygen_phase_since = time.monotonic()
        self.logger.event("engine", "cycle_started",
                          {"fresh": fresh, "run_started_at":
                           self.run_state.get("run_started_at")})
        self.notice("info", "Cycle started: the engine is controlling the reactor")
        return self.status()

    def stop_cycle(self, reason: str = "operator request") -> Dict:
        """Hand control back and leave every engine-driven output off.

        The run clock is kept, so the cycle can be resumed without losing the
        day count or the dose history.
        """
        with self._lock:
            self.run_state["cycle_active"] = False
            self._save_run_state()
        self.all_off(f"cycle stopped: {reason}")
        self.logger.event("engine", "cycle_stopped", {"reason": reason})
        self.notice("info", f"Cycle stopped ({reason}); every output is off")
        return self.status()

    def reset_run(self) -> Dict:
        self.config.set_path("general.run_started_at", None)
        with self._lock:
            self.run_state = {"dumps": [], "doses": {}, "run_started_at": None,
                              "cycle_active": False}
            self._save_run_state()
        self.all_off("run cleared")
        self.logger.event("engine", "run_reset", {})
        return {"run_started_at": None}

    def run_elapsed_days(self) -> Optional[float]:
        started = self.run_state.get("run_started_at") or \
            self.config.get("general.run_started_at")
        if not started:
            return None
        try:
            start = datetime.fromisoformat(started)
        except ValueError:
            return None
        return max(0.0, (datetime.now() - start).total_seconds() / 86400.0)

    # ================================================================ util
    def notice(self, level: str, message: str) -> None:
        with self._lock:
            self.notices.insert(0, {"ts": time.time(), "level": level, "message": message})
            del self.notices[40:]

    def _on_config_change(self, snapshot: Dict) -> None:
        """Push new configuration into every object without restarting."""
        with self._lock:
            self.backend.configure(snapshot)
            self.sensors.configure(snapshot)
            self.logger.configure()
            hw = snapshot["hardware"]
            channels = hw["channels"]
            gpio = hw["gpio"]
            rates = snapshot.get("dosing", {}).get("flow_rates_oz_per_min", {})
            for device in self.devices.values():
                device.configure(snapshot)                           # type: ignore[attr-defined]
            self.fans.reconfigure([channels["fan_a"], channels["fan_b"]])
            self.light.reconfigure(channels["light"])
            self.humidifier.set_pin(gpio["humidifier"], hw.get("humidifier_active_high", True))
            self.humidifier.max_on_s = float(
                snapshot["environment"]["humidity"].get("humidifier_max_on_s", 120.0))
            self.humidifier.min_off_s = float(
                snapshot["environment"]["humidity"].get("humidifier_min_off_s", 60.0))
            self.peltier_fan.set_pin(gpio["peltier_fan"], hw.get("peltier_fan_active_high", True))
            self.oxygen_fan.set_pin(gpio["oxygen_fan"], hw.get("oxygen_fan_active_high", True))
            for name, pump in self.pumps.items():
                pump.reconfigure(channels[f"pump_{name}"],
                                 float(hw["pumps"][name]["max_run_s"]),
                                 float(rates.get(name, 2.0)))

    # ============================================================== thread
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="control", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=4.0)
        self.all_off("shutdown")
        self.logger.close()
        self.backend.close()

    def _run(self) -> None:
        last = time.monotonic()
        while not self._stop.is_set():
            started = time.monotonic()
            # Clamp dt so a suspended host cannot make ramps jump; the duty
            # governor still sees the real elapsed time through its deadlines.
            dt = min(1.0, max(0.0, started - last))
            last = started
            try:
                self.step(dt, started)
                self.loop_error = None
            except Exception as exc:                                # noqa: BLE001
                self.loop_error = str(exc)
                self.logger.event("engine", "loop_error", {"error": str(exc)})
                self.notice("serious", f"Control loop error: {exc}")
            self.last_loop_ms = (time.monotonic() - started) * 1000.0
            self.loop_count += 1
            self._stop.wait(LOOP_INTERVAL_S)

    # ================================================================ step
    def step(self, dt: float, now: float) -> None:
        frame = self.sensors.poll(now)
        self.peltier.update_heatsink_temps(dict(frame.get("heatsink", {})))

        if not self.estop and self.mode == "auto":
            if self.cycle_active:
                self._auto_control(frame, now)
            else:
                self.control_notes["cycle"] = "stopped — nothing is being driven"
                self._ensure_all_off()
        if self.estop:
            self._ensure_all_off()

        for device in self.devices.values():
            device.tick(dt, now)                                     # type: ignore[attr-defined]

        self._ph_waste_control(frame, now)
        self._dosing(frame, now)

        self.logger.maybe_write(self.sample(frame), now)

        if now - self._last_prune > 3600:
            self._last_prune = now
            removed = self.logger.prune()
            if removed:
                self.logger.event("logger", "pruned", {"files": removed})

    # --------------------------------------------------------- automatic
    def _auto_control(self, frame: Dict, now: float) -> None:
        self.control_notes["cycle"] = "running"
        env = self.config.section("environment")
        if not env.get("enabled", True):
            self.control_notes["environment"] = "automatic control is off"
            return
        self.control_notes["environment"] = "running"
        self._control_temperature(env, frame, now)
        self._control_humidity(env, frame, now)
        self._control_oxygen(env, now)
        self._control_fans(env, frame)
        self._control_light(env, now)

    def _control_temperature(self, env: Dict, frame: Dict, now: float) -> None:
        cfg = env.get("temperature", {})
        temp = frame.get("temp_c")
        if not cfg.get("enabled", True) or temp is None:
            self.control_notes["temperature"] = "disabled or no reading"
            return
        setpoint = float(cfg.get("setpoint_c", 25.0))
        band = float(cfg.get("deadband_c", 0.5))
        error = temp - setpoint
        governor = self.peltier.governor

        if not cfg.get("peltier_enabled", True) or self.peltier.fault:
            self.peltier.off("auto")
            self.control_notes["temperature"] = "Peltier disabled or faulted"
            return
        if governor.state == governor.COOLDOWN:
            self.control_notes["temperature"] = (
                f"duty cooldown {governor.cooldown_remaining(now):.0f} s")
            if cfg.get("cooling_fan_with_peltier", True) and self.peltier_fan.on:
                pass                       # keep the heatsink fan running through cooldown
            return

        ceiling = min(self.peltier.max_duty, governor.allowed_percent(now))
        if abs(error) <= band:
            self.peltier.off("auto")
            self.control_notes["temperature"] = f"within deadband ({temp:.2f} C)"
        else:
            direction = "cold" if error > 0 else "hot"
            # Proportional over a 3 C span, floored so it actually does something.
            demand = min(1.0, (abs(error) - band) / 3.0)
            percent = max(ceiling * 0.4, ceiling * demand)
            try:
                self.peltier.set_output(direction, percent, "auto")
                self.control_notes["temperature"] = (
                    f"{direction} {percent:.0f} % (error {error:+.2f} C)")
            except RuntimeError as exc:
                self.control_notes["temperature"] = str(exc)

        if cfg.get("cooling_fan_with_peltier", True):
            want_fan = self.peltier.duty > 0 or (frame.get("heatsink_max_c") or 0) > 35
            if want_fan and not self.peltier_fan.on:
                try:
                    self.peltier_fan.turn_on(source="auto")
                except RuntimeError:
                    pass
            elif not want_fan and self.peltier_fan.on and self.peltier_fan.source == "auto":
                self.peltier_fan.turn_off("auto")

    def _control_humidity(self, env: Dict, frame: Dict, now: float) -> None:
        cfg = env.get("humidity", {})
        humidity = frame.get("humidity_pct")
        if not cfg.get("enabled", True) or humidity is None:
            self.control_notes["humidity"] = "disabled or no reading"
            return
        setpoint = float(cfg.get("setpoint_pct", 60.0))
        band = float(cfg.get("deadband_pct", 3.0))
        if humidity < setpoint - band and not self.humidifier.on:
            try:
                self.humidifier.turn_on(float(cfg.get("humidifier_max_on_s", 120.0)), "auto")
                self.control_notes["humidity"] = f"humidifier on ({humidity:.1f} %)"
            except RuntimeError as exc:
                self.control_notes["humidity"] = str(exc)
        elif humidity > setpoint + band and self.humidifier.on:
            self.humidifier.turn_off("auto")
            self.control_notes["humidity"] = f"humidifier off ({humidity:.1f} %)"
        else:
            self.control_notes["humidity"] = f"{humidity:.1f} % vs {setpoint:.1f} %"

    def _control_oxygen(self, env: Dict, now: float) -> None:
        cfg = env.get("oxygen", {})
        mode = cfg.get("mode", "cycle")
        if not cfg.get("enabled", True) or mode == "off":
            if self.oxygen_fan.on and self.oxygen_fan.source == "auto":
                self.oxygen_fan.turn_off("auto")
            self.control_notes["oxygen"] = "disabled"
            return
        if mode == "always_on":
            if not self.oxygen_fan.on:
                self.oxygen_fan.turn_on(source="auto")
            self.control_notes["oxygen"] = "always on"
            return
        on_s = max(1.0, float(cfg.get("on_s", 300.0)))
        off_s = max(1.0, float(cfg.get("off_s", 900.0)))
        elapsed = now - self._oxygen_phase_since
        if self._oxygen_on and elapsed >= on_s:
            self.oxygen_fan.turn_off("auto")
            self._oxygen_on = False
            self._oxygen_phase_since = now
        elif not self._oxygen_on and elapsed >= off_s:
            try:
                self.oxygen_fan.turn_on(source="auto")
                self._oxygen_on = True
                self._oxygen_phase_since = now
            except RuntimeError:
                pass
        elif self._oxygen_on != self.oxygen_fan.on:
            self._oxygen_on = self.oxygen_fan.on
        remaining = (on_s if self._oxygen_on else off_s) - elapsed
        self.control_notes["oxygen"] = (
            f"{'on' if self._oxygen_on else 'off'}, next change in {max(0, remaining):.0f} s")

    def _control_fans(self, env: Dict, frame: Dict) -> None:
        cfg = env.get("circulation_fans", {})
        if not cfg.get("enabled", True) or cfg.get("mode") == "off":
            if self.fans.percent > 0 and self.fans.source.startswith("auto"):
                self.fans.set_percent(0.0, "auto")
            self.control_notes["fans"] = "disabled"
            return
        if cfg.get("mode") == "fixed":
            target = float(cfg.get("fixed_percent", 50.0))
            self.control_notes["fans"] = f"fixed {target:.0f} %"
        else:
            reference = frame.get("heatsink_max_c")
            if reference is None:
                reference = frame.get("temp_c")
            if reference is None:
                self.control_notes["fans"] = "no reading: fail-safe 100 %"
                target = 100.0
            else:
                on_c = float(cfg.get("auto_on_c", 32.0))
                off_c = float(cfg.get("auto_off_c", 29.0))
                full_c = float(cfg.get("auto_full_c", 50.0))
                minimum = float(cfg.get("min_percent", 30.0))
                if reference <= off_c:
                    target = 0.0
                elif reference >= on_c or self.fans.percent > 0:
                    span = max(0.1, full_c - on_c)
                    fraction = max(0.0, min(1.0, (reference - on_c) / span))
                    target = minimum + fraction * (100.0 - minimum)
                else:
                    target = 0.0
                self.control_notes["fans"] = f"auto {target:.0f} % ({reference:.1f} C)"
        if abs(target - self.fans.percent) >= 1.0:
            self.fans.set_percent(target, "auto")

    def _control_light(self, env: Dict, now: float) -> None:
        cfg = env.get("light", {})
        if not cfg.get("enabled", True) or cfg.get("mode") == "off":
            if self.light.percent > 0 and self.light.source.startswith("auto"):
                self.light.set_percent(0.0, "auto")
            self.control_notes["light"] = "disabled"
            return
        if cfg.get("mode") == "fixed":
            target = float(cfg.get("fixed_percent", 60.0))
            self.control_notes["light"] = f"fixed {target:.0f} %"
        else:
            brightness = float(cfg.get("brightness_percent", 80.0))
            on_min = _parse_hhmm(cfg.get("on_time", "06:00"), 360)
            off_min = _parse_hhmm(cfg.get("off_time", "22:00"), 1320)
            clock = datetime.now()
            minute = clock.hour * 60 + clock.minute + clock.second / 60.0
            if on_min <= off_min:
                lit = on_min <= minute < off_min
            else:                       # photoperiod spans midnight
                lit = minute >= on_min or minute < off_min
            target = brightness if lit else 0.0
            self.control_notes["light"] = (
                f"{'day' if lit else 'night'} -> {target:.0f} % "
                f"({cfg.get('on_time')}-{cfg.get('off_time')})")
        fade_minutes = float(cfg.get("fade_minutes", 0.0))
        if abs(target - self.light.percent) >= 0.5 and self.light.fade_to is None:
            if fade_minutes > 0:
                self.light.fade(target, fade_minutes * 60.0, "auto")
            else:
                self.light.set_percent(target, "auto")

    # ------------------------------------------------------- pH / waste
    def _ph_waste_control(self, frame: Dict, now: float) -> None:
        cfg = self.config.section("ph_control")
        state = self.run_state.setdefault("ph", {"hits": 0, "last_dump_ts": None,
                                                 "stage": "idle", "stage_until": None})
        if not cfg.get("enabled", True) or not self.cycle_active or self.estop:
            self.control_notes["ph_control"] = (
                "disabled" if not cfg.get("enabled", True) else "waiting for the cycle")
            return
        ph = frame.get("ph")
        cutoff = float(cfg.get("waste_cutoff_ph", 5.5))
        below = cfg.get("cutoff_direction", "below") == "below"

        # Finish an in-progress dump / refill sequence first.
        stage = state.get("stage", "idle")
        if stage == "dumping":
            if not self.pumps["waste"].on:
                if cfg.get("refill_after_dump", True):
                    pump = self.pumps.get(cfg.get("refill_pump", "initial"))
                    try:
                        if pump:
                            pump.run_for(float(cfg.get("refill_run_s", 30.0)), "ph-refill")
                        state["stage"] = "refilling"
                    except Exception as exc:                        # noqa: BLE001
                        self.notice("warning", f"Refill failed: {exc}")
                        state["stage"] = "idle"
                else:
                    state["stage"] = "idle"
                self._save_run_state()
            self.control_notes["ph_control"] = "dumping broth to waste"
            return
        if stage == "refilling":
            pump = self.pumps.get(cfg.get("refill_pump", "initial"))
            if pump is None or not pump.on:
                state["stage"] = "idle"
                self._save_run_state()
                self.notice("info", "pH dump cycle complete")
            self.control_notes["ph_control"] = "refilling with fresh broth"
            return

        if ph is None:
            self.control_notes["ph_control"] = "no pH reading"
            return

        triggered = ph <= cutoff if below else ph >= cutoff
        if triggered:
            state["hits"] = int(state.get("hits", 0)) + 1
        else:
            state["hits"] = 0
        needed = max(1, int(cfg.get("confirm_samples", 3)))
        self.control_notes["ph_control"] = (
            f"pH {ph:.2f} vs cutoff {cutoff:.2f} ({state['hits']}/{needed})")

        if state["hits"] < needed:
            return

        cooldown = float(cfg.get("waste_cooldown_s", 600.0))
        last = state.get("last_dump_ts")
        if last and (time.time() - float(last)) < cooldown:
            self.control_notes["ph_control"] = (
                f"pH {ph:.2f} past cutoff; dump cooldown "
                f"{cooldown - (time.time() - float(last)):.0f} s")
            return

        day_ago = time.time() - 86400
        recent = [t for t in self.run_state.get("dumps", []) if float(t) >= day_ago]
        if len(recent) >= int(cfg.get("max_dumps_per_day", 6)):
            self.control_notes["ph_control"] = "daily dump limit reached"
            self.notice("warning", "pH past cutoff but the daily dump limit is reached")
            return

        try:
            if cfg.get("pause_reuse_during_dump", True) and self.pumps["reuse"].on:
                self.pumps["reuse"].turn_off("ph-dump")
            self.pumps["waste"].run_for(float(cfg.get("waste_pump_run_s", 45.0)), "ph-dump")
            state.update({"hits": 0, "stage": "dumping", "last_dump_ts": time.time()})
            self.run_state.setdefault("dumps", []).append(time.time())
            self.run_state["dumps"] = recent + [time.time()]
            self._save_run_state()
            self.logger.event("ph_control", "waste_dump", {"ph": ph, "cutoff": cutoff})
            self.notice("warning", f"pH {ph:.2f} past cutoff {cutoff:.2f}: broth sent to waste")
        except Exception as exc:                                    # noqa: BLE001
            self.notice("serious", f"Waste dump failed: {exc}")

    # ---------------------------------------------------------- dosing
    def schedule_plan(self, pump_name: str) -> Dict:
        """Resolve a pump's phase plan against the current run day."""
        dosing = self.config.section("dosing")
        schedule = dosing.get("schedules", {}).get(pump_name, {})
        phases = schedule.get("phases", [])
        elapsed = self.run_elapsed_days()
        out = {"pump": pump_name, "enabled": bool(schedule.get("enabled", False)),
               "elapsed_days": elapsed, "phases": [], "current": None,
               "current_index": None, "total_days": 0.0}
        cursor = 0.0
        for index, phase in enumerate(phases):
            days = float(phase.get("days", 0))
            entry = {"index": index, "name": phase.get("name", f"Phase {index + 1}"),
                     "start_day": cursor, "end_day": cursor + days,
                     "days": days, "amount_oz": float(phase.get("amount_oz", 0)),
                     "every_hours": float(phase.get("every_hours", 24) or 24),
                     "active": False}
            entry["doses_per_day"] = (24.0 / entry["every_hours"]
                                      if entry["every_hours"] > 0 else 0)
            entry["total_oz"] = entry["amount_oz"] * entry["doses_per_day"] * days
            if elapsed is not None and cursor <= elapsed < cursor + days:
                entry["active"] = True
                out["current"] = entry
                out["current_index"] = index
            cursor += days
            out["phases"].append(entry)
        out["total_days"] = cursor
        if (out["current"] is None and elapsed is not None and phases
                and elapsed >= cursor and schedule.get("repeat_last_phase", True)):
            last = dict(out["phases"][-1])
            last["active"] = True
            last["note"] = "last phase repeating"
            out["current"] = last
            out["current_index"] = len(phases) - 1
        return out

    def _reuse_decision(self, dosing: Dict, frame: Dict) -> Tuple[str, str]:
        """Choose which pump serves a replenishment, and say why.

        The broth in the loop is worth sending round again for as long as its
        pH says it still is: the same reading the waste cutoff watches, kept a
        margin clear of it so nothing is pumped back in that is about to be
        dumped.  Fresh broth is the fallback, never the default.
        """
        cfg = self.config.section("ph_control")
        cutoff = float(cfg.get("waste_cutoff_ph", 5.5))
        below = cfg.get("cutoff_direction", "below") == "below"
        margin = abs(float(dosing.get("reuse_margin_ph", 0.2)))
        ph = frame.get("ph")

        if ph is None:
            return "initial", "no pH reading — drawing fresh"
        # Just after a dump the reuse reservoir is empty; running that pump
        # would only pull air.
        if dosing.get("reuse_lockout_after_dump", True):
            last = (self.run_state.get("ph") or {}).get("last_dump_ts")
            cooldown = float(cfg.get("waste_cooldown_s", 600.0))
            if last and (time.time() - float(last)) < cooldown:
                return "initial", "reservoir emptied by the last dump — drawing fresh"

        limit = cutoff + margin if below else cutoff - margin
        spent = ph <= limit if below else ph >= limit
        if spent:
            return "initial", (f"pH {ph:.2f} is past the reuse limit "
                               f"{limit:.2f} — broth is spent, drawing fresh")
        return "reuse", f"pH {ph:.2f} still good (reuse down to {limit:.2f})"

    def _dosing(self, frame: Dict, now: float) -> None:
        dosing = self.config.section("dosing")
        if not dosing.get("enabled", True) or not self.cycle_active or self.estop:
            self.control_notes["dosing"] = (
                "disabled" if not dosing.get("enabled", True) else "waiting for the cycle")
            return
        if self.run_elapsed_days() is None:
            self.control_notes["dosing"] = "no run started"
            return
        # A dump sequence is already driving the pumps; do not fight it.
        stage = (self.run_state.get("ph") or {}).get("stage", "idle")
        if stage in ("dumping", "refilling"):
            self.control_notes["dosing"] = f"held — pH {stage}"
            return
        doses = self.run_state.setdefault("doses", {})
        if dosing.get("replenish_source", "reuse_while_ph_ok") == "reuse_while_ph_ok":
            self._dosing_reuse_first(dosing, frame, doses)
            return
        notes = []
        for name in ("initial", "reuse"):
            plan = self.schedule_plan(name)
            if not plan["enabled"] or not plan["current"]:
                notes.append(f"{name}: idle")
                continue
            phase = plan["current"]
            interval_s = max(60.0, phase["every_hours"] * 3600.0)
            last = doses.get(name, {}).get("ts")
            due = last is None or (time.time() - float(last)) >= interval_s
            if due:
                pump = self.pumps[name]
                if pump.on:
                    continue
                try:
                    pump.dispense_oz(phase["amount_oz"], f"schedule:{phase['name']}")
                    doses[name] = {"ts": time.time(), "oz": phase["amount_oz"],
                                   "phase": phase["name"]}
                    self._save_run_state()
                    self.logger.event(f"pump_{name}", "scheduled_dose",
                                      {"oz": phase["amount_oz"], "phase": phase["name"]})
                    self.notice("info", f"{name} pump dosed {phase['amount_oz']:.2f} oz "
                                        f"({phase['name']})")
                except Exception as exc:                            # noqa: BLE001
                    self.notice("warning", f"{name} dose failed: {exc}")
            next_at = (float(last) + interval_s) if last else time.time()
            notes.append(f"{name}: {phase['amount_oz']:.2f} oz every "
                         f"{phase['every_hours']:g} h, next "
                         f"{datetime.fromtimestamp(next_at).strftime('%H:%M')}")
        self.control_notes["dosing"] = "; ".join(notes)

    def _dosing_reuse_first(self, dosing: Dict, frame: Dict, doses: Dict) -> None:
        """Serve one replenishment schedule from whichever source pH picks."""
        plan = self.schedule_plan("initial")
        if not plan["enabled"] or not plan["current"]:
            self.control_notes["dosing"] = "replenishment: idle"
            return
        phase = plan["current"]
        interval_s = max(60.0, phase["every_hours"] * 3600.0)
        last = doses.get("replenish", {}).get("ts")
        source, why = self._reuse_decision(dosing, frame)

        if last is None or (time.time() - float(last)) >= interval_s:
            pump = self.pumps[source]
            if not pump.on:
                try:
                    pump.dispense_oz(phase["amount_oz"],
                                     f"replenish:{phase['name']}:{source}")
                    doses["replenish"] = {"ts": time.time(), "oz": phase["amount_oz"],
                                          "phase": phase["name"], "source": source}
                    self._save_run_state()
                    self.logger.event(f"pump_{source}", "replenish",
                                      {"oz": phase["amount_oz"], "phase": phase["name"],
                                       "source": source, "reason": why})
                    self.notice("info",
                                f"Replenished {phase['amount_oz']:.2f} oz from "
                                f"{'reused broth' if source == 'reuse' else 'fresh broth'}"
                                f" ({why})")
                except Exception as exc:                            # noqa: BLE001
                    self.notice("warning", f"{source} replenishment failed: {exc}")
            last = doses.get("replenish", {}).get("ts", last)

        next_at = (float(last) + interval_s) if last else time.time()
        self.control_notes["dosing"] = (
            f"replenishing from {'reuse' if source == 'reuse' else 'fresh'} — {why}; "
            f"{phase['amount_oz']:.2f} oz every {phase['every_hours']:g} h, next "
            f"{datetime.fromtimestamp(next_at).strftime('%H:%M')}")
        self.control_notes["replenish_source"] = source

    # ============================================================ commands
    def require_manual(self) -> None:
        if self.mode != "manual":
            raise RuntimeError(
                "Switch to MANUAL mode before driving components by hand "
                "(the control engine would otherwise override you).")

    def set_mode(self, mode: str) -> Dict:
        if mode not in ("auto", "manual"):
            raise ValueError("Mode must be 'auto' or 'manual'")
        with self._lock:
            self.mode = mode
        self.logger.event("engine", "mode", {"mode": mode})
        self.notice("info", f"Mode set to {mode.upper()}")
        return {"mode": mode}

    def emergency_stop(self, reason: str = "operator request") -> Dict:
        with self._lock:
            self.estop = True
            self.estop_reason = reason
        self.all_off(f"emergency stop: {reason}")
        self.peltier.emergency_stop(reason)
        self.logger.event("engine", "emergency_stop", {"reason": reason})
        self.notice("serious", f"EMERGENCY STOP: {reason}")
        return self.status()

    def clear_emergency(self) -> Dict:
        with self._lock:
            self.estop = False
            self.estop_reason = None
        self.peltier.reset_fault()
        self.logger.event("engine", "emergency_cleared", {})
        self.notice("info", "Emergency stop cleared")
        return self.status()

    def all_off(self, reason: str = "all off") -> Dict:
        for device in self.devices.values():
            try:
                device.all_off()                                     # type: ignore[attr-defined]
            except Exception as exc:                                # noqa: BLE001
                self.logger.event("engine", "all_off_error", {"error": str(exc)})
        self.logger.event("engine", "all_off", {"reason": reason})
        return {"ok": True, "reason": reason}

    def _ensure_all_off(self) -> None:
        for device in self.devices.values():
            status = device.status()                                 # type: ignore[attr-defined]
            if status.get("on") or status.get("percent", 0) > 0 or status.get("duty_percent", 0) > 0:
                device.all_off()                                     # type: ignore[attr-defined]

    def command(self, device_key: str, action: str, payload: Dict) -> Dict:
        """Manual command entry point used by the API."""
        if self.estop and action not in ("reset_fault",):
            raise RuntimeError("Emergency stop is active: clear it first")
        device = self.devices.get(device_key)
        if device is None:
            raise KeyError(f"Unknown component '{device_key}'")
        source = payload.get("source", "manual")
        if source == "manual":
            self.require_manual()

        if device_key == "peltier":
            if action == "set":
                return self.peltier.set_output(payload.get("direction", "cold"),
                                               float(payload.get("percent", 0)), source)
            if action == "off":
                return self.peltier.off(source)
            if action == "module":
                return self.peltier.set_module(int(payload["number"]),
                                               bool(payload["enabled"]), source)
            if action == "reset_fault":
                return self.peltier.reset_fault()
            if action == "stop":
                return self.peltier.emergency_stop(payload.get("reason", "manual stop"))
            raise ValueError(f"Unknown Peltier action '{action}'")

        if device_key == "circulation_fans":
            if action == "set":
                return self.fans.set_percent(float(payload.get("percent", 0)), source)
            if action == "off":
                return self.fans.set_percent(0.0, source)
            raise ValueError(f"Unknown fan action '{action}'")

        if device_key == "light":
            if action == "set":
                return self.light.set_percent(float(payload.get("percent", 0)), source)
            if action == "fade":
                return self.light.fade(float(payload.get("percent", 0)),
                                       float(payload.get("seconds", 5)), source)
            if action == "off":
                return self.light.set_percent(0.0, source)
            raise ValueError(f"Unknown light action '{action}'")

        if device_key.startswith("pump_"):
            pump = self.pumps[device_key[5:]]
            if action == "on":
                return pump.run_for(payload.get("seconds") and float(payload["seconds"]), source)
            if action == "off":
                return pump.turn_off(source)
            if action == "dispense":
                return pump.dispense_oz(float(payload["ounces"]), source)
            raise ValueError(f"Unknown pump action '{action}'")

        # GPIO switches
        if action == "on":
            seconds = payload.get("seconds")
            return device.turn_on(float(seconds) if seconds else None, source)  # type: ignore
        if action == "off":
            return device.turn_off(source)                            # type: ignore
        raise ValueError(f"Unknown action '{action}' for {device_key}")

    # ============================================================== status
    def sample(self, frame: Optional[Dict] = None) -> Dict:
        frame = frame if frame is not None else self.sensors.frame
        peltier = self.peltier.status()
        return {
            "ts": frame.get("ts", time.time()),
            "iso": frame.get("iso"),
            "sensors": {
                "temp_c": _round(frame.get("temp_c"), 3),
                "temp_sht_c": _round(frame.get("temp_sht_c"), 3),
                "temp_bmp_c": _round(frame.get("temp_bmp_c"), 3),
                "humidity_pct": _round(frame.get("humidity_pct"), 2),
                "pressure_hpa": _round(frame.get("pressure_hpa"), 3),
                "altitude_m": _round(frame.get("altitude_m"), 2),
                "dew_point_c": _round(frame.get("dew_point_c"), 2),
                "ph": _round(frame.get("ph"), 3),
                "ph_volts": _round(frame.get("ph_volts"), 4),
                "heatsink_max_c": _round(frame.get("heatsink_max_c"), 2),
                "heatsink": frame.get("heatsink", {}),
            },
            "actuators": {
                "peltier": {"direction": peltier["direction"],
                            "duty_percent": peltier["duty_percent"],
                            "governor_state": peltier["governor"]["state"],
                            "modules": peltier["modules"]},
                "circulation_fans_percent": self.fans.status()["percent"],
                "light_percent": self.light.status()["percent"],
                "humidifier_on": self.humidifier.on,
                "peltier_fan_on": self.peltier_fan.on,
                "oxygen_fan_on": self.oxygen_fan.on,
                "pumps": {name: {"on": pump.on,
                                 "dispensed_oz_total": round(pump.dispensed_oz_total, 3)}
                          for name, pump in self.pumps.items()},
            },
            "control": {
                "mode": self.mode,
                "estop": self.estop,
                "cycle_active": self.cycle_active,
                "environment_enabled": bool(self.config.get("environment.enabled", False)),
                "dosing_enabled": bool(self.config.get("dosing.enabled", False)),
                "run_day": _round(self.run_elapsed_days(), 4),
                "notes": dict(self.control_notes),
            },
        }

    def status(self) -> Dict:
        sensors = self.sensors.status()
        devices = {key: device.status() for key, device in self.devices.items()}  # type: ignore
        health = self.backend.health()
        alarms = list(sensors["alarms"])
        for key, status in devices.items():
            if status.get("fault"):
                alarms.append({"key": key, "label": status["label"], "level": "critical",
                               "message": status["fault"]})
            elif status.get("last_error"):
                alarms.append({"key": key, "label": status["label"], "level": "warning",
                               "message": status["last_error"]})
        for name, entry in health.items():
            if not entry.get("ok"):
                alarms.append({"key": name, "label": name, "level": "serious",
                               "message": entry.get("error") or "unavailable"})
        return {
            "ok": True,
            "ts": time.time(),
            "backend": {"name": self.backend.name, "simulated": self.backend.simulated,
                        "platform": "windows" if paths.IS_WINDOWS else "posix",
                        "is_pi": hal.is_raspberry_pi(),
                        # Which python is running matters: a missing sensor
                        # library is nearly always installed for another one.
                        "python": sys.executable},
            "mode": self.mode,
            "estop": self.estop,
            "estop_reason": self.estop_reason,
            "uptime_s": round(time.time() - self.started_at, 1),
            "loop": {"count": self.loop_count, "last_ms": round(self.last_loop_ms, 2),
                     "error": self.loop_error},
            "sensors": sensors,
            "devices": devices,
            "health": health,
            "alarms": alarms,
            "notices": list(self.notices),
            "control_notes": dict(self.control_notes),
            "logging": self.logger.status(),
            "cycle": {"active": self.cycle_active,
                      "environment": bool(self.config.get("environment.enabled", True)),
                      "dosing": bool(self.config.get("dosing.enabled", True)),
                      "ph_control": bool(self.config.get("ph_control.enabled", True))},
            "run": {"started_at": self.run_state.get("run_started_at")
                    or self.config.get("general.run_started_at"),
                    "elapsed_days": _round(self.run_elapsed_days(), 4),
                    "dumps_24h": len([t for t in self.run_state.get("dumps", [])
                                      if float(t) >= time.time() - 86400]),
                    "doses": self.run_state.get("doses", {}),
                    "ph_stage": self.run_state.get("ph", {}).get("stage", "idle"),
                    "cycle_active": self.cycle_active},
            "schedules": {name: self.schedule_plan(name) for name in ("initial", "reuse")},
        }


def _round(value, digits: int):
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None
