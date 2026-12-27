"""HTTP server and REST API (standard library only).

Using http.server keeps the Pi install dependency-free: no pip wheels have to
build on the device, and the same code runs unchanged on Windows.
"""

import json
import mimetypes
import os
import posixpath
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from . import config as cfgmod
from . import paths
from .config import ConfigStore
from .engine import Engine

Handler = Callable[[Dict, Dict], object]


class Api:
    """Route table.  Each handler receives (query, body) and returns JSON data."""

    def __init__(self, engine: Engine, config: ConfigStore, shutdown=None) -> None:
        self.engine = engine
        self.config = config
        self.shutdown_hook = shutdown
        self.routes: Dict[Tuple[str, str], Handler] = {}
        self._register()

    def route(self, method: str, path: str):
        def decorator(func: Handler) -> Handler:
            self.routes[(method, path)] = func
            return func
        return decorator

    def dispatch(self, method: str, path: str, query: Dict, body: Dict):
        handler = self.routes.get((method, path))
        if handler is None:
            raise KeyError(path)
        return handler(query, body)

    # ------------------------------------------------------------ routes
    def _register(self) -> None:
        engine = self.engine
        config = self.config

        @self.route("GET", "/api/status")
        def _status(query, body):
            return engine.status()

        @self.route("GET", "/api/live")
        def _live(query, body):
            frame = engine.sensors.frame
            sample = engine.sample(frame)
            sample["alarms"] = engine.sensors.alarms
            sample["devices"] = {k: d.status() for k, d in engine.devices.items()}
            sample["logging"] = engine.logger.status()
            return sample

        @self.route("GET", "/api/series")
        def _series(query, body):
            minutes = float((query.get("minutes") or ["30"])[0])
            return {"minutes": minutes, "points": engine.logger.series(minutes)}

        @self.route("GET", "/api/events")
        def _events(query, body):
            limit = int((query.get("limit") or ["200"])[0])
            return {"events": list(engine.logger.events)[-limit:][::-1]}

        # ---------------- configuration ----------------
        @self.route("GET", "/api/config")
        def _get_config(query, body):
            return config.data

        @self.route("POST", "/api/config")
        def _patch_config(query, body):
            data = config.update(body or {})
            engine.logger.event("config", "update", {"keys": list((body or {}).keys())})
            return data

        @self.route("POST", "/api/config/section")
        def _replace_section(query, body):
            name = body.get("section")
            if not name:
                raise ValueError("A 'section' name is required")
            data = config.replace_section(name, body.get("value"))
            engine.logger.event("config", "replace_section", {"section": name})
            return data

        @self.route("POST", "/api/config/reset")
        def _reset_config(query, body):
            return config.reset((body or {}).get("section"))

        # ---------------- mode & safety ----------------
        @self.route("POST", "/api/mode")
        def _mode(query, body):
            return engine.set_mode((body or {}).get("mode", "auto"))

        @self.route("POST", "/api/estop")
        def _estop(query, body):
            return engine.emergency_stop((body or {}).get("reason", "operator request"))

        @self.route("POST", "/api/estop/clear")
        def _estop_clear(query, body):
            return engine.clear_emergency()

        @self.route("POST", "/api/all-off")
        def _all_off(query, body):
            return engine.all_off((body or {}).get("reason", "operator request"))

        # ---------------- manual control ----------------
        @self.route("POST", "/api/command")
        def _command(query, body):
            body = body or {}
            return engine.command(body["device"], body.get("action", "off"),
                                  body.get("payload", {}))

        # ---------------- cycle ----------------
        @self.route("POST", "/api/peltier/duty-profile/reset")
        def _duty_reset(query, body):
            """Put the duty governor back to the commissioned profile."""
            config.update({"hardware": {"peltier": {
                "duty_cycle": dict(cfgmod.RECOMMENDED_DUTY_CYCLE)}}})
            return {"ok": True,
                    "duty_cycle": config.get("hardware.peltier.duty_cycle")}

        @self.route("POST", "/api/cycle/start")
        def _cycle_start(query, body):
            return engine.start_cycle(fresh=bool((body or {}).get("fresh", True)))

        @self.route("POST", "/api/cycle/stop")
        def _cycle_stop(query, body):
            return engine.stop_cycle((body or {}).get("reason", "operator request"))

        # ---------------- shutdown ----------------
        @self.route("POST", "/api/shutdown")
        def _shutdown(query, body):
            """Confirmed exit: every output off, then the process ends."""
            if not (body or {}).get("confirm"):
                raise ValueError("Shutting down needs a confirmation")
            reason = (body or {}).get("reason", "operator exit")
            engine.logger.event("engine", "shutdown_requested", {"reason": reason})
            hook = self.shutdown_hook

            def run_shutdown():
                time.sleep(0.4)                 # let this response reach the page
                if hook:
                    hook(reason)
                else:                           # embedded use: stop what we own
                    engine.stop()
                    os._exit(0)

            threading.Thread(target=run_shutdown, name="shutdown", daemon=True).start()
            return {"ok": True, "message": "Shutting down: every output is being "
                                           "driven off.", "reason": reason}

        # ---------------- run & schedules ----------------
        @self.route("POST", "/api/run/start")
        def _run_start(query, body):
            return engine.start_run()

        @self.route("POST", "/api/run/reset")
        def _run_reset(query, body):
            return engine.reset_run()

        @self.route("GET", "/api/schedules")
        def _schedules(query, body):
            return {"schedules": {name: engine.schedule_plan(name)
                                  for name in ("initial", "reuse")},
                    "dosing": config.section("dosing")}

        # ---------------- sensors ----------------
        @self.route("POST", "/api/sensors/read")
        def _sensors_read(query, body):
            return engine.sensors.poll(force=True)

        @self.route("GET", "/api/sensors/ph")
        def _ph_read(query, body):
            samples = query.get("samples")
            return engine.sensors.read_ph_volts(int(samples[0]) if samples else None)

        @self.route("POST", "/api/sensors/ph/calibrate")
        def _ph_calibrate(query, body):
            points = (body or {}).get("points", [])
            if len(points) < 2:
                raise ValueError("Calibration needs at least two buffer points")
            xs = [float(p["volts"]) for p in points]
            ys = [float(p["ph"]) for p in points]
            if max(xs) - min(xs) < 0.05:
                raise ValueError("The buffers gave almost the same voltage; check the probe")
            n = len(points)
            mx, my = sum(xs) / n, sum(ys) / n
            sxx = sum((x - mx) ** 2 for x in xs)
            slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
            intercept = my - slope * mx
            max_error = max(abs(slope * x + intercept - y) for x, y in zip(xs, ys))
            payload = {
                "slope": slope, "intercept": intercept,
                "calibrated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "points": [{"ph": y, "volts": round(x, 5)} for y, x in zip(ys, xs)],
                "max_fit_error_ph": round(max_error, 4),
                "probe_efficiency_pct": round(3.5 / slope * 100, 1) if slope > 0 else 0.0,
            }
            engine.sensors.save_calibration(payload)
            return payload

        @self.route("POST", "/api/sensors/ph/calibration/clear")
        def _ph_cal_clear(query, body):
            engine.sensors.clear_calibration()
            return {"ok": True}

        # ---------------- logs ----------------
        @self.route("GET", "/api/logs")
        def _logs(query, body):
            return {"files": engine.logger.files(), "status": engine.logger.status()}

        @self.route("POST", "/api/logs/rotate")
        def _logs_rotate(query, body):
            engine.logger.close_file()
            return {"ok": True}

        @self.route("POST", "/api/logs/sample")
        def _logs_sample(query, body):
            return {"written": engine.logger.write(engine.sample())}

        @self.route("POST", "/api/logs/prune")
        def _logs_prune(query, body):
            return {"removed": engine.logger.prune()}


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "TEGRA/1.0"
    api: Api = None                                                 # type: ignore
    quiet = True

    # HTTP/1.1 so the dashboard can keep its connections open.  Under 1.0 every
    # one of the three polls a second built a new TCP connection and dropped it
    # into TIME_WAIT; after a while the browser's per-host pool is full of
    # sockets going nowhere and the page stops updating, while a fresh client
    # still works.  Every response here sends Content-Length, which is what
    # keep-alive requires.
    protocol_version = "HTTP/1.1"
    # Do not let an abandoned connection hold its thread for ever.
    timeout = 65

    def log_message(self, fmt, *args):                              # noqa: A003
        if not self.quiet:
            super().log_message(fmt, *args)

    # ---------------------------------------------------------- helpers
    def _send_json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> Dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise ValueError(f"Invalid JSON body: {exc}") from exc
        return data if isinstance(data, dict) else {"value": data}

    def _safe_path(self, url_path: str) -> Optional[str]:
        relative = posixpath.normpath(unquote(url_path)).lstrip("/")
        if relative in ("", "."):
            relative = "index.html"
        full = os.path.normpath(os.path.join(paths.WEB_DIR, relative.replace("/", os.sep)))
        if not full.startswith(os.path.normpath(paths.WEB_DIR)):
            return None
        return full

    # ------------------------------------------------------------ verbs
    def do_GET(self):                                               # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            return self._handle_api("GET", parsed)
        if parsed.path.startswith("/download/"):
            return self._download(parsed.path[len("/download/"):])
        return self._serve_static(parsed.path)

    def do_POST(self):                                              # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            return self._handle_api("POST", parsed)
        self._send_json({"error": "Not found"}, 404)

    def _handle_api(self, method: str, parsed) -> None:
        query = parse_qs(parsed.query)
        try:
            body = self._read_body() if method == "POST" else {}
            result = self.api.dispatch(method, parsed.path, query, body)
            self._send_json(result if isinstance(result, (dict, list)) else {"result": result})
        except KeyError as exc:
            self._send_json({"error": f"Unknown endpoint or key: {exc}"}, 404)
        except (ValueError, TypeError) as exc:
            self._send_json({"error": str(exc)}, 400)
        except (RuntimeError, PermissionError) as exc:
            self._send_json({"error": str(exc)}, 409)
        except Exception as exc:                                    # noqa: BLE001
            self._send_json({"error": str(exc),
                             "trace": traceback.format_exc(limit=4)}, 500)

    def _serve_static(self, url_path: str) -> None:
        full = self._safe_path(url_path)
        if full is None:
            return self._send_json({"error": "Forbidden"}, 403)
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if not os.path.isfile(full):
            full = os.path.join(paths.WEB_DIR, "index.html")        # single-page fallback
            if not os.path.isfile(full):
                return self._send_json({"error": "Not found"}, 404)
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        with open(full, "rb") as handle:
            data = handle.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _download(self, name: str) -> None:
        name = os.path.basename(unquote(name))
        full = os.path.join(paths.LOG_DIR, name)
        if not os.path.isfile(full):
            return self._send_json({"error": "No such log file"}, 404)
        with open(full, "rb") as handle:
            data = handle.read()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def build_server(engine: Engine, config: ConfigStore,
                 host: Optional[str] = None, port: Optional[int] = None,
                 shutdown=None):
    host = host or config.get("server.host", "127.0.0.1")
    port = int(port or config.get("server.port", 8800))
    handler = type("BoundHandler", (RequestHandler,),
                   {"api": Api(engine, config, shutdown)})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def serve_forever(httpd) -> threading.Thread:
    thread = threading.Thread(target=httpd.serve_forever, name="http", daemon=True)
    thread.start()
    return thread
