"""Sensor hub: polling, smoothing, calibration, alarms and health."""

import json
import os
import statistics
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Deque, Dict, List, Optional

from . import paths
from .hal import Backend


def _mean(values) -> Optional[float]:
    values = [v for v in values if v is not None]
    return statistics.fmean(values) if values else None


class SensorHub:
    """Reads every sensor on its own cadence and publishes one combined frame."""

    def __init__(self, backend: Backend, config: Dict, emit=None) -> None:
        self._backend = backend
        self._config = config
        self._emit = emit or (lambda *a, **k: None)
        self._lock = threading.RLock()
        self._buffers: Dict[str, Deque[float]] = {}
        self._last_poll = 0.0
        self._last_ph_poll = 0.0
        self._last_ds_poll = 0.0
        self._fail_counts: Dict[str, int] = {}
        self._status: Dict[str, Dict] = {}
        self.ph_calibration = self.load_calibration()
        self.frame: Dict = self._empty_frame()
        self.heatsink: Dict[str, Optional[float]] = {}
        self.alarms: List[Dict] = []

    # ------------------------------------------------------------ config
    def configure(self, config: Dict) -> None:
        with self._lock:
            self._config = config

    def _cfg(self) -> Dict:
        return self._config.get("sensors", {})

    @staticmethod
    def _empty_frame() -> Dict:
        return {
            "ts": time.time(), "iso": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "temp_c": None, "temp_sht_c": None, "temp_bmp_c": None,
            "humidity_pct": None, "pressure_hpa": None, "altitude_m": None,
            "ph": None, "ph_volts": None, "dew_point_c": None,
            "heatsink_max_c": None, "heatsink": {},
        }

    # --------------------------------------------------------- smoothing
    def _smooth(self, key: str, value: Optional[float], samples: int) -> Optional[float]:
        if value is None:
            return None
        samples = max(1, int(samples))
        buffer = self._buffers.get(key)
        if buffer is None or buffer.maxlen != samples:
            buffer = deque(buffer or [], maxlen=samples)
            self._buffers[key] = buffer
        buffer.append(float(value))
        return statistics.fmean(buffer)

    def _mark(self, name: str, ok: bool, error: Optional[str] = None) -> None:
        entry = self._status.setdefault(name, {"ok": True, "error": None, "fails": 0,
                                               "last_ok_ts": None})
        if ok:
            entry.update({"ok": True, "error": None, "fails": 0, "last_ok_ts": time.time()})
        else:
            entry["fails"] += 1
            entry["ok"] = False
            entry["error"] = error

    # -------------------------------------------------------- pH support
    def load_calibration(self) -> Dict:
        try:
            with open(paths.PH_CAL_FILE, encoding="utf-8") as handle:
                data = json.load(handle)
            float(data["slope"]); float(data["intercept"])
            return data
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    def save_calibration(self, data: Dict) -> Dict:
        paths.ensure_dirs()
        tmp = paths.PH_CAL_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(tmp, paths.PH_CAL_FILE)
        with self._lock:
            self.ph_calibration = data
        self._emit("ph", "calibration_saved", {"slope": data.get("slope"),
                                               "intercept": data.get("intercept")})
        return data

    def clear_calibration(self) -> None:
        try:
            os.remove(paths.PH_CAL_FILE)
        except OSError:
            pass
        with self._lock:
            self.ph_calibration = {}

    def ph_from_volts(self, volts: float) -> float:
        cfg = self._cfg().get("ph", {})
        cal = self.ph_calibration or {}
        slope = float(cal.get("slope", cfg.get("nominal_slope", 3.5)))
        intercept = float(cal.get("intercept", cfg.get("nominal_intercept", 0.0)))
        return slope * volts + intercept + float(cfg.get("offset_ph", 0.0))

    def read_ph_volts(self, samples: Optional[int] = None) -> Dict:
        """One averaged pH measurement, taken on demand."""
        cfg = self._cfg().get("ph", {})
        count = int(samples or cfg.get("samples_per_read", 30))
        address = int(cfg.get("ads_address", 0x48))
        channel = int(cfg.get("ads_channel", 0))
        full_scale = float(cfg.get("full_scale_v", 4.096))
        values: List[float] = []
        for _ in range(max(5, count)):
            values.append(self._backend.read_ads_volts(address, channel, full_scale))
            time.sleep(0.005)
        values.sort()
        trim = len(values) // 5
        core = values[trim:len(values) - trim] or values
        volts = statistics.fmean(core)
        return {"volts": volts, "spread_v": values[-1] - values[0],
                "ph": self.ph_from_volts(volts), "samples": len(values)}

    # ------------------------------------------------------------- polls
    def poll(self, now: Optional[float] = None, force: bool = False) -> Dict:
        now = now if now is not None else time.monotonic()
        cfg = self._cfg()
        interval = float(cfg.get("poll_interval_s", 1.0))
        if not force and (now - self._last_poll) < interval:
            return self.frame
        self._last_poll = now

        frame = self._empty_frame()

        sht_cfg = cfg.get("sht40", {})
        if sht_cfg.get("enabled", True):
            try:
                temperature, humidity = self._backend.read_sht40()
                temperature += float(sht_cfg.get("temp_offset_c", 0.0))
                humidity += float(sht_cfg.get("humidity_offset_pct", 0.0))
                samples = int(sht_cfg.get("smoothing_samples", 3))
                frame["temp_sht_c"] = self._smooth("sht_t", temperature, samples)
                frame["humidity_pct"] = self._smooth("sht_rh", humidity, samples)
                self._mark("sht40", True)
            except Exception as exc:                                # noqa: BLE001
                self._mark("sht40", False, str(exc))

        bmp_cfg = cfg.get("bmp388", {})
        if bmp_cfg.get("enabled", True):
            try:
                pressure, temperature, altitude = self._backend.read_bmp388()
                pressure += float(bmp_cfg.get("pressure_offset_hpa", 0.0))
                temperature += float(bmp_cfg.get("temp_offset_c", 0.0))
                samples = int(bmp_cfg.get("smoothing_samples", 3))
                frame["pressure_hpa"] = self._smooth("bmp_p", pressure, samples)
                frame["temp_bmp_c"] = self._smooth("bmp_t", temperature, samples)
                if bmp_cfg.get("show_altitude", False):
                    frame["altitude_m"] = altitude
                self._mark("bmp388", True)
            except Exception as exc:                                # noqa: BLE001
                self._mark("bmp388", False, str(exc))

        source = cfg.get("temperature_source", "average")
        if source == "sht40":
            frame["temp_c"] = frame["temp_sht_c"]
        elif source == "bmp388":
            frame["temp_c"] = frame["temp_bmp_c"]
        else:
            frame["temp_c"] = _mean([frame["temp_sht_c"], frame["temp_bmp_c"]])

        if frame["temp_c"] is not None and frame["humidity_pct"] is not None:
            frame["dew_point_c"] = self._dew_point(frame["temp_c"], frame["humidity_pct"])

        # pH on its own slower cadence
        ph_cfg = cfg.get("ph", {})
        previous = self.frame
        if ph_cfg.get("enabled", True):
            if force or (now - self._last_ph_poll) >= float(ph_cfg.get("read_interval_s", 15.0)):
                self._last_ph_poll = now
                try:
                    reading = self.read_ph_volts()
                    samples = int(ph_cfg.get("smoothing_samples", 3))
                    frame["ph"] = self._smooth("ph", reading["ph"], samples)
                    frame["ph_volts"] = reading["volts"]
                    self._mark("ph", True)
                except Exception as exc:                            # noqa: BLE001
                    self._mark("ph", False, str(exc))
            else:
                frame["ph"] = previous.get("ph")
                frame["ph_volts"] = previous.get("ph_volts")

        # DS18B20 heatsinks
        ds_cfg = cfg.get("ds18b20", {})
        if ds_cfg.get("enabled", True):
            if force or (now - self._last_ds_poll) >= float(ds_cfg.get("check_interval_s", 2.0)):
                self._last_ds_poll = now
                temps: Dict[str, Optional[float]] = {}
                ids = list(ds_cfg.get("module1_ids", [])) + list(ds_cfg.get("module2_ids", []))
                for sensor_id in ids:
                    try:
                        temps[sensor_id] = self._backend.read_ds18b20(sensor_id)
                        self._mark(f"ds18b20:{sensor_id}", True)
                    except Exception as exc:                        # noqa: BLE001
                        temps[sensor_id] = None
                        self._mark(f"ds18b20:{sensor_id}", False, str(exc))
                self.heatsink = temps
            frame["heatsink"] = dict(self.heatsink)
            values = [v for v in self.heatsink.values() if v is not None]
            frame["heatsink_max_c"] = max(values) if values else None
        else:
            frame["heatsink"] = {}

        frame["ts"] = time.time()
        frame["iso"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        with self._lock:
            self.frame = frame
            self.alarms = self._evaluate_alarms(frame)
        return frame

    @staticmethod
    def _dew_point(temp_c: float, rh_pct: float) -> float:
        rh = max(1.0, min(100.0, rh_pct))
        a, b = 17.62, 243.12
        gamma = (a * temp_c) / (b + temp_c) + __import__("math").log(rh / 100.0)
        return (b * gamma) / (a - gamma)

    # ------------------------------------------------------------ alarms
    def _evaluate_alarms(self, frame: Dict) -> List[Dict]:
        rules = self._cfg().get("alarms", {})
        mapping = {
            "temp_c": ("Temperature", frame.get("temp_c"), "C"),
            "humidity_pct": ("Humidity", frame.get("humidity_pct"), "%"),
            "pressure_hpa": ("Pressure", frame.get("pressure_hpa"), "hPa"),
            "ph": ("pH", frame.get("ph"), ""),
            "heatsink_c": ("Heatsink", frame.get("heatsink_max_c"), "C"),
        }
        out: List[Dict] = []
        for key, (label, value, unit) in mapping.items():
            rule = rules.get(key, {})
            if not rule.get("enabled", True) or value is None:
                continue
            if value < float(rule.get("low", -1e9)):
                out.append({"key": key, "label": label, "level": "warning",
                            "message": f"{label} {value:.2f}{unit} below "
                                       f"{float(rule['low']):.2f}{unit}"})
            elif value > float(rule.get("high", 1e9)):
                out.append({"key": key, "label": label, "level": "warning",
                            "message": f"{label} {value:.2f}{unit} above "
                                       f"{float(rule['high']):.2f}{unit}"})
        for name, entry in self._status.items():
            if not entry.get("ok"):
                out.append({"key": name, "label": name, "level": "serious",
                            "message": f"{name} read failure: {entry.get('error')}"})
        return out

    # ------------------------------------------------------------ status
    def status(self) -> Dict:
        with self._lock:
            return {
                "frame": dict(self.frame),
                "sensors": {k: dict(v) for k, v in self._status.items()},
                "alarms": list(self.alarms),
                "ph_calibration": dict(self.ph_calibration),
                "available_ds18b20": self._backend.list_ds18b20(),
            }
