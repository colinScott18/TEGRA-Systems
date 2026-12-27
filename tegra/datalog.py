"""Data logging.

Samples are written to a JSON file that stays valid at all times: the closing
``]}`` is rewritten after every append, so the file can be opened with
``json.load`` even if the Pi loses power between samples.

A separate newline-delimited event log records commands, faults and state
changes, and an in-memory ring buffer feeds the dashboard charts.
"""

import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime
from typing import Deque, Dict, List, Optional

from . import paths


class DataLogger:
    def __init__(self, config, emit_source: str = "logger") -> None:
        self._config = config                      # ConfigStore
        self._lock = threading.RLock()
        self._handle = None
        self._path: Optional[str] = None
        self._tail = 0
        self._count = 0
        self._first_sample_ts: Optional[float] = None
        self._last_write = 0.0
        self._last_buffer_push = 0.0
        self._rotation_key: Optional[str] = None
        self.buffer: Deque[Dict] = deque(maxlen=self._buffer_size())
        self.events: Deque[Dict] = deque(maxlen=500)
        self.total_written = 0
        self.last_error: Optional[str] = None
        paths.ensure_dirs()

    # ------------------------------------------------------------ config
    def _cfg(self) -> Dict:
        return self._config.section("logging")

    def _buffer_size(self) -> int:
        try:
            return max(60, int(self._config.get("logging.live_buffer_points", 3600)))
        except Exception:                                           # noqa: BLE001
            return 3600

    def configure(self) -> None:
        with self._lock:
            size = self._buffer_size()
            if self.buffer.maxlen != size:
                self.buffer = deque(self.buffer, maxlen=size)

    # --------------------------------------------------------- rotation
    def _rotation_token(self, when: datetime, rotation: str) -> str:
        if rotation == "hourly":
            return when.strftime("%Y%m%d-%H")
        if rotation == "single":
            return "all"
        if rotation == "size":
            return "size"
        return when.strftime("%Y%m%d")

    def _file_for(self, token: str) -> str:
        if token == "all":
            return os.path.join(paths.LOG_DIR, "tegra-log.json")
        if token == "size":
            index = 0
            while True:
                candidate = os.path.join(paths.LOG_DIR, f"tegra-{index:05d}.json")
                if not os.path.exists(candidate):
                    return candidate
                limit = float(self._cfg().get("max_file_mb", 64.0)) * 1024 * 1024
                if os.path.getsize(candidate) < limit:
                    return candidate
                index += 1
        return os.path.join(paths.LOG_DIR, f"tegra-{token}.json")

    #: Written after every append so the file on disk is always valid JSON.
    FOOTER = b"\n  ]\n}\n"

    def _open_file(self, path: str) -> None:
        """Open a log file in binary mode and find where new samples go.

        Binary mode matters: the append position is a byte offset, and text
        mode would translate newlines on Windows and desynchronise it.
        """
        exists = os.path.exists(path) and os.path.getsize(path) > 16
        if exists:
            handle = open(path, "r+b")
            data = handle.read()
            # Only the real footer ends the document.  Searching for "]}"
            # would match inside a sample (every sample contains a list).
            match = re.search(rb"\]\s*\}\s*$", data)
            if match is None:
                handle.close()
                os.replace(path, f"{path}.damaged.{int(time.time())}")
                self._open_file(path)
                return
            self._tail = match.start()
            try:
                existing = json.loads((data[:self._tail] + self.FOOTER).decode("utf-8"))
                self._count = len(existing.get("samples", []))
            except (ValueError, UnicodeDecodeError):
                self._count = data.count(b'{"ts"')
            handle.seek(self._tail)
            self._handle = handle
        else:
            handle = open(path, "wb")
            header = {
                "reactor": self._config.get("general.reactor_name", "TEGRA Reactor"),
                "created": datetime.now().isoformat(timespec="seconds"),
                "interval_s": float(self._cfg().get("interval_s", 10.0)),
                "schema": ["ts", "iso", "sensors", "actuators", "control"],
            }
            handle.write(b"{\n")
            handle.write(b'  "meta": ' + json.dumps(header).encode("utf-8") + b",\n")
            handle.write(b'  "samples": [')
            self._tail = handle.tell()
            self._count = 0
            self._handle = handle
        self._path = path

    def _ensure_file(self) -> None:
        rotation = str(self._cfg().get("file_rotation", "daily"))
        token = self._rotation_token(datetime.now(), rotation)
        if rotation == "size" and self._handle is not None and self._path:
            limit = float(self._cfg().get("max_file_mb", 64.0)) * 1024 * 1024
            if self._handle.tell() >= limit:
                self.close_file()
        if self._handle is None or token != self._rotation_key:
            self.close_file()
            self._rotation_key = token
            self._open_file(self._file_for(token))

    def close_file(self) -> None:
        if self._handle is not None:
            try:
                self._handle.flush()
                self._handle.close()
            except Exception:                                       # noqa: BLE001
                pass
        self._handle = None
        self._path = None

    # ------------------------------------------------------------- write
    def maybe_write(self, sample: Dict, now: Optional[float] = None) -> bool:
        """Append a sample if the configured interval has elapsed."""
        now = now if now is not None else time.monotonic()
        cfg = self._cfg()
        with self._lock:
            # The chart buffer is decimated: one point a second is plenty, and
            # it keeps /api/series small enough to send on every refresh.
            if (now - self._last_buffer_push) >= float(cfg.get("live_buffer_interval_s", 1.0)):
                self._last_buffer_push = now
                self.buffer.append(self._compact(sample))
            if not cfg.get("enabled", True):
                return False
            interval = max(0.2, float(cfg.get("interval_s", 10.0)))
            if (now - self._last_write) < interval:
                return False
            self._last_write = now
            return self.write(sample)

    def write(self, sample: Dict) -> bool:
        with self._lock:
            try:
                self._ensure_file()
                assert self._handle is not None
                indent = 2 if self._cfg().get("pretty", False) else None
                text = json.dumps(sample, indent=indent, default=str)
                if indent:
                    text = "\n".join("    " + line for line in text.splitlines())
                    prefix = "\n" if self._count == 0 else ",\n"
                else:
                    prefix = "\n    " if self._count == 0 else ",\n    "
                self._handle.seek(self._tail)
                self._handle.write((prefix + text).encode("utf-8"))
                self._tail = self._handle.tell()
                self._handle.write(self.FOOTER)
                self._handle.truncate()
                self._handle.flush()
                self._count += 1
                self.total_written += 1
                if self._first_sample_ts is None:
                    self._first_sample_ts = sample.get("ts")
                self.last_error = None
                return True
            except Exception as exc:                                # noqa: BLE001
                self.last_error = str(exc)
                self.close_file()
                return False

    @staticmethod
    def _compact(sample: Dict) -> Dict:
        """One flat row per chart point: small to serialise, easy to plot."""
        sensors = sample.get("sensors", {})
        actuators = sample.get("actuators", {})
        peltier = actuators.get("peltier", {})
        pumps = actuators.get("pumps", {})
        return {
            "ts": sample.get("ts"),
            "temp_c": sensors.get("temp_c"),
            "humidity_pct": sensors.get("humidity_pct"),
            "pressure_hpa": sensors.get("pressure_hpa"),
            "ph": sensors.get("ph"),
            "dew_point_c": sensors.get("dew_point_c"),
            "heatsink_max_c": sensors.get("heatsink_max_c"),
            "peltier_duty": peltier.get("duty_percent"),
            "peltier_dir": peltier.get("direction"),
            "fans_pct": actuators.get("circulation_fans_percent"),
            "light_pct": actuators.get("light_percent"),
            "humidifier": 1 if actuators.get("humidifier_on") else 0,
            "oxygen_fan": 1 if actuators.get("oxygen_fan_on") else 0,
            "peltier_fan": 1 if actuators.get("peltier_fan_on") else 0,
            "pump_initial": 1 if pumps.get("initial", {}).get("on") else 0,
            "pump_reuse": 1 if pumps.get("reuse", {}).get("on") else 0,
            "pump_waste": 1 if pumps.get("waste", {}).get("on") else 0,
        }

    # ------------------------------------------------------------ events
    def event(self, device: str, action: str, detail: Dict) -> None:
        entry = {"ts": time.time(), "iso": datetime.now().isoformat(timespec="milliseconds"),
                 "device": device, "action": action, "detail": detail}
        with self._lock:
            self.events.append(entry)
            if not self._config.get("logging.log_commands", True):
                return
            try:
                paths.ensure_dirs()
                with open(paths.EVENT_LOG_FILE, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, default=str) + "\n")
            except Exception as exc:                                # noqa: BLE001
                self.last_error = str(exc)

    # ---------------------------------------------------------- housekeep
    def prune(self) -> List[str]:
        days = int(self._cfg().get("retain_days", 90) or 0)
        if days <= 0:
            return []
        cutoff = time.time() - days * 86400
        removed = []
        for name in os.listdir(paths.LOG_DIR):
            path = os.path.join(paths.LOG_DIR, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    if self._path and os.path.samefile(path, self._path):
                        continue
                    os.remove(path)
                    removed.append(name)
            except OSError:
                continue
        return removed

    def files(self) -> List[Dict]:
        out = []
        try:
            names = sorted(os.listdir(paths.LOG_DIR), reverse=True)
        except OSError:
            return out
        for name in names:
            path = os.path.join(paths.LOG_DIR, name)
            if not os.path.isfile(path):
                continue
            try:
                stat = os.stat(path)
            except OSError:
                continue
            out.append({"name": name, "bytes": stat.st_size,
                        "modified": datetime.fromtimestamp(stat.st_mtime)
                        .isoformat(timespec="seconds"),
                        "active": bool(self._path and os.path.basename(self._path) == name)})
        return out

    def status(self) -> Dict:
        with self._lock:
            return {
                "enabled": bool(self._cfg().get("enabled", True)),
                "interval_s": float(self._cfg().get("interval_s", 10.0)),
                "rotation": self._cfg().get("file_rotation", "daily"),
                "current_file": os.path.basename(self._path) if self._path else None,
                "samples_in_file": self._count,
                "samples_written": self.total_written,
                "buffer_points": len(self.buffer),
                "retain_days": self._cfg().get("retain_days", 90),
                "last_error": self.last_error,
                "log_dir": paths.LOG_DIR,
            }

    def series(self, minutes: float = 30.0) -> List[Dict]:
        cutoff = time.time() - minutes * 60.0
        with self._lock:
            return [s for s in self.buffer if s.get("ts", 0) >= cutoff]

    def close(self) -> None:
        self.close_file()
