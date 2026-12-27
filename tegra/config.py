"""Configuration store.

The whole configuration is one JSON document. It is deep-merged over DEFAULTS
on load, so a config file written by an older version keeps working and new
keys appear with their default value.

Writes are atomic (temp file + os.replace) so a power cut during a save cannot
leave a truncated config behind.
"""

import copy
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

from . import paths

# ---------------------------------------------------------------------------
# Defaults.  Every tunable in the application appears here.
# ---------------------------------------------------------------------------
DEFAULTS: Dict[str, Any] = {
    "general": {
        "reactor_name": "TEGRA Reactor",
        "run_started_at": None,          # ISO8601; set when a run is started
        "timezone_note": "local system time",
    },

    # ---------------- data logging ----------------
    "logging": {
        "enabled": True,
        "interval_s": 10.0,              # how often a sample row is written
        "file_rotation": "daily",        # daily | hourly | size | single
        "max_file_mb": 64.0,             # used when file_rotation == "size"
        "retain_days": 90,               # 0 = keep forever
        "pretty": False,                 # pretty-print the JSON log file
        "log_commands": True,            # record every actuator command
        "live_buffer_points": 3600,      # in-memory points kept for the charts
        "live_buffer_interval_s": 1.0,   # chart resolution (one point a second)
    },

    # ---------------- sensors ----------------
    "sensors": {
        "poll_interval_s": 1.0,
        "sht40": {
            "enabled": True,
            "addresses": [0x44, 0x45, 0x46],
            "temp_offset_c": 0.0,
            "humidity_offset_pct": 0.0,
            "smoothing_samples": 3,
        },
        "bmp388": {
            "enabled": True,
            "addresses": [0x77, 0x76],
            "temp_offset_c": 0.0,
            "pressure_offset_hpa": 0.0,
            "sea_level_hpa": 1013.25,
            "show_altitude": False,
            "smoothing_samples": 3,
        },
        "ph": {
            "enabled": True,
            "ads_address": 0x48,
            "ads_channel": 0,
            "full_scale_v": 4.096,
            "samples_per_read": 30,
            "read_interval_s": 15.0,
            "nominal_slope": 3.5,
            "nominal_intercept": 0.0,
            "offset_ph": 0.0,
            "smoothing_samples": 3,
        },
        "ds18b20": {
            "enabled": True,
            "module1_ids": [],           # heatsink sensors, Peltier module 1
            "module2_ids": [],           # heatsink sensors, Peltier module 2
            "max_temp_c": 60.0,
            "check_interval_s": 2.0,
            "max_read_failures": 3,
        },
        "temperature_source": "average",  # average | sht40 | bmp388
        "alarms": {
            "temp_c": {"low": 15.0, "high": 40.0, "enabled": True},
            "humidity_pct": {"low": 20.0, "high": 95.0, "enabled": True},
            "pressure_hpa": {"low": 850.0, "high": 1100.0, "enabled": True},
            "ph": {"low": 4.0, "high": 9.0, "enabled": True},
            "heatsink_c": {"low": -10.0, "high": 55.0, "enabled": True},
        },
    },

    # ---------------- environment set points ----------------
    "environment": {
        # The engine owns the chamber by default: set the parameters, then
        # start the cycle.  Turn this off to leave the chamber to you.
        "enabled": True,
        "temperature": {
            "enabled": True,
            "setpoint_c": 25.0,
            "deadband_c": 0.5,           # no action inside setpoint +/- deadband
            "peltier_enabled": True,
            "cooling_fan_with_peltier": True,
        },
        "humidity": {
            "enabled": True,
            "setpoint_pct": 60.0,
            "deadband_pct": 3.0,
            "humidifier_max_on_s": 120.0,
            "humidifier_min_off_s": 60.0,
        },
        "oxygen": {
            "enabled": True,
            "mode": "cycle",             # cycle | always_on | off
            "on_s": 300.0,
            "off_s": 900.0,
        },
        "circulation_fans": {
            "enabled": True,
            "mode": "auto",              # auto | fixed | off
            "fixed_percent": 50.0,
            "auto_on_c": 32.0,
            "auto_off_c": 29.0,
            "auto_full_c": 50.0,
            "min_percent": 30.0,
            "kick_start_percent": 100.0,
            "kick_start_s": 0.6,
        },
        "light": {
            "enabled": True,
            "mode": "photoperiod",       # photoperiod | fixed | off
            "fixed_percent": 60.0,
            "on_time": "06:00",
            "off_time": "22:00",
            "brightness_percent": 80.0,
            "fade_minutes": 15.0,
            "max_percent": 100.0,
            "gamma": 1.0,
        },
    },

    # ---------------- pH-driven waste handling ----------------
    "ph_control": {
        "enabled": True,
        "waste_cutoff_ph": 5.5,          # at/below this the broth is dumped
        "cutoff_direction": "below",     # below | above
        "confirm_samples": 3,            # consecutive readings needed
        "waste_pump_run_s": 45.0,
        "waste_cooldown_s": 600.0,       # minimum gap between dump cycles
        "refill_after_dump": True,
        "refill_pump": "initial",
        "refill_run_s": 30.0,
        "pause_reuse_during_dump": True,
        "max_dumps_per_day": 6,
    },

    # ---------------- dosing schedules ----------------
    # Each pump has a list of phases.  A phase runs for `days` days from the end
    # of the previous phase and delivers `amount_oz` every `every_hours`.
    "dosing": {
        "enabled": True,
        # How a scheduled replenishment is served.
        #   "reuse_while_ph_ok" — one schedule (the 'initial' one) sets how much
        #       and how often; the broth already in the loop is sent back round
        #       with the reuse pump for as long as its pH says it is still good,
        #       and fresh broth is drawn only once it is spent.
        #   "schedules" — the older behaviour: the initial and reuse schedules
        #       each run on their own, pH playing no part.
        "replenish_source": "reuse_while_ph_ok",
        # Stop reusing this far before the waste cutoff, so broth that is about
        # to be dumped is not pumped back into the chamber first.
        "reuse_margin_ph": 0.2,
        # The reuse reservoir is empty just after a dump, so do not run the
        # reuse pump dry while the dump cooldown is still running.
        "reuse_lockout_after_dump": True,
        "flow_rates_oz_per_min": {"initial": 2.0, "reuse": 2.0, "waste": 3.0},
        "schedules": {
            "initial": {
                "enabled": True,
                "phases": [
                    {"name": "Start-up", "days": 4, "amount_oz": 5.0, "every_hours": 24.0},
                    {"name": "Maintenance", "days": 21, "amount_oz": 3.0, "every_hours": 24.0},
                ],
                "repeat_last_phase": True,
            },
            "reuse": {
                "enabled": False,
                "phases": [
                    {"name": "Recirculate", "days": 28, "amount_oz": 4.0, "every_hours": 12.0},
                ],
                "repeat_last_phase": True,
            },
        },
    },

    # ---------------- hardware limits / wiring ----------------
    "hardware": {
        "i2c_bus": 1,
        "pca9685_address": 0x40,
        "pca9685_frequency_hz": 1000,
        "channels": {
            "fan_a": 0, "fan_b": 1,
            "pump_initial": 4, "pump_reuse": 5, "pump_waste": 6,
            "light": 15,
        },
        "gpio": {"humidifier": 23, "peltier_fan": 24, "oxygen_fan": 25},
        "humidifier_active_high": True,
        "peltier_fan_active_high": True,
        "oxygen_fan_active_high": True,
        "pumps": {
            "initial": {"max_run_s": 120.0},
            "reuse": {"max_run_s": 120.0},
            "waste": {"max_run_s": 180.0},
        },
        "peltier": {
            "pwm_frequency_hz": 25000,
            # None = auto-detect, as Controllers/peltier_controller.py does.
            # Set e.g. "pwmchip0" to pin it to one chip.
            "pwm_chip": None,
            "rpwm_pins": [13, 19],
            "lpwm_pins": [12, 18],
            "cold_uses": "RPWM",
            "supply_voltage_v": 12.0,
            "abs_max_duty_percent": 75.0,
            "ramp_rate_pct_per_s": 10.0,
            "direction_dwell_s": 15.0,
            "modules": [
                {"number": 1, "r_en_pin": 5, "l_en_pin": 6, "enabled": True},
                {"number": 2, "r_en_pin": 17, "l_en_pin": 27, "enabled": True},
            ],
            # The mandatory duty-cycle governor.  These are hard caps: the
            # engine and the manual page cannot exceed them.
            "duty_cycle": {
                "stage1_percent": 75.0,
                "stage1_seconds": 10.0,
                "stage2_percent": 50.0,
                "stage2_seconds": 20.0,
                "cooldown_seconds": 300.0,
            },
        },
    },

    # ---------------- UI ----------------
    "ui": {
        "accent": "#86D3FF",
        "chart_window_minutes": 30,
        "refresh_ms": 1000,
        "fullscreen": True,
        "kiosk": True,
    },

    "server": {"host": "127.0.0.1", "port": 8800, "open_browser": True},
}

# The duty governor's profile is the operator's to set from the dashboard.
# What stays fixed are the limits of the machine itself: a duty cycle is a
# percentage, and a duration cannot be negative.  Everything between those
# bounds is a decision about the hardware, not about the software.
HARD_CAPS = {
    "hardware.peltier.abs_max_duty_percent": 100.0,
    "hardware.peltier.duty_cycle.stage1_percent": 100.0,
    "hardware.peltier.duty_cycle.stage2_percent": 100.0,
    "hardware.peltier.duty_cycle.stage1_seconds": 3600.0,
    "hardware.peltier.duty_cycle.stage2_seconds": 3600.0,
    "hardware.peltier.duty_cycle.cooldown_seconds": 86400.0,
}
HARD_FLOORS = {
    "hardware.peltier.abs_max_duty_percent": 0.0,
    "hardware.peltier.duty_cycle.stage1_percent": 0.0,
    "hardware.peltier.duty_cycle.stage2_percent": 0.0,
    "hardware.peltier.duty_cycle.stage1_seconds": 0.1,
    "hardware.peltier.duty_cycle.stage2_seconds": 0.1,
    "hardware.peltier.duty_cycle.cooldown_seconds": 0.0,
}

# What the profile is set to when "restore the recommended profile" is used:
# the figures the reactor was commissioned with.
RECOMMENDED_DUTY_CYCLE = {
    "stage1_percent": 75.0,
    "stage1_seconds": 10.0,
    "stage2_percent": 50.0,
    "stage2_seconds": 20.0,
    "cooldown_seconds": 300.0,
}


def _deep_merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (over or {}).items():
        if key in out and isinstance(out[key], dict) and isinstance(value, dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _get_path(doc: Dict[str, Any], dotted: str) -> Any:
    node: Any = doc
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _set_path(doc: Dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    node = doc
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


class ConfigStore:
    """Thread-safe configuration document with atomic persistence."""

    def __init__(self, path: Optional[str] = None) -> None:
        self._path = path or paths.CONFIG_FILE
        self._lock = threading.RLock()
        self._data = copy.deepcopy(DEFAULTS)
        self._listeners: List[Any] = []
        self.load()

    # ----------------------------------------------------------- loading
    def load(self) -> None:
        raw: Dict[str, Any] = {}
        try:
            with open(self._path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except FileNotFoundError:
            pass
        except (ValueError, OSError):
            backup = f"{self._path}.corrupt.{int(time.time())}"
            try:
                os.replace(self._path, backup)
            except OSError:
                pass
            raw = {}
        with self._lock:
            self._data = self._sanitize(_deep_merge(DEFAULTS, raw))

    def _sanitize(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        for dotted, cap in HARD_CAPS.items():
            value = _get_path(doc, dotted)
            try:
                if value is None or float(value) > cap:
                    _set_path(doc, dotted, cap)
            except (TypeError, ValueError):
                _set_path(doc, dotted, cap)
        for dotted, floor in HARD_FLOORS.items():
            value = _get_path(doc, dotted)
            try:
                if value is None or float(value) < floor:
                    _set_path(doc, dotted, floor)
            except (TypeError, ValueError):
                _set_path(doc, dotted, floor)
        return doc

    # ------------------------------------------------------------ access
    @property
    def data(self) -> Dict[str, Any]:
        """A snapshot copy; safe to hand to JSON serialisation."""
        with self._lock:
            return copy.deepcopy(self._data)

    def get(self, dotted: str, default: Any = None) -> Any:
        with self._lock:
            value = _get_path(self._data, dotted)
        return default if value is None else value

    def section(self, name: str) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data.get(name, {}))

    # ------------------------------------------------------------ update
    def update(self, patch: Dict[str, Any], save: bool = True) -> Dict[str, Any]:
        """Deep-merge `patch` into the configuration and persist it."""
        with self._lock:
            merged = self._sanitize(_deep_merge(self._data, patch or {}))
            self._data = merged
            snapshot = copy.deepcopy(merged)
        if save:
            self.save()
        for listener in list(self._listeners):
            try:
                listener(snapshot)
            except Exception:
                pass
        return snapshot

    def set_path(self, dotted: str, value: Any, save: bool = True) -> Dict[str, Any]:
        patch: Dict[str, Any] = {}
        node = patch
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
        return self.update(patch, save=save)

    def replace_section(self, name: str, value: Any, save: bool = True) -> Dict[str, Any]:
        """Replace a whole section outright (needed for list-valued settings)."""
        with self._lock:
            self._data[name] = copy.deepcopy(value)
            self._data = self._sanitize(self._data)
            snapshot = copy.deepcopy(self._data)
        if save:
            self.save()
        for listener in list(self._listeners):
            try:
                listener(snapshot)
            except Exception:
                pass
        return snapshot

    def reset(self, section: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if section:
                self._data[section] = copy.deepcopy(DEFAULTS.get(section, {}))
            else:
                self._data = copy.deepcopy(DEFAULTS)
            snapshot = copy.deepcopy(self._data)
        self.save()
        return snapshot

    def on_change(self, callback) -> None:
        self._listeners.append(callback)

    # -------------------------------------------------------------- save
    def save(self) -> None:
        paths.ensure_dirs()
        with self._lock:
            payload = json.dumps(self._data, indent=2, sort_keys=False)
        tmp = f"{self._path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self._path)
