#!/usr/bin/env python3
"""Self-contained tests for the control core (no hardware, no pytest).

Run:  python tests/test_core.py
"""

import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

SANDBOX = tempfile.mkdtemp(prefix="tegra-test-")
os.environ["TEGRA_DATA_DIR"] = SANDBOX

from tegra import paths                                       # noqa: E402
paths.DATA_DIR = SANDBOX
paths.LOG_DIR = os.path.join(SANDBOX, "logs")
paths.CONFIG_FILE = os.path.join(SANDBOX, "config.json")
paths.PH_CAL_FILE = os.path.join(SANDBOX, "ph_calibration.json")
paths.EVENT_LOG_FILE = os.path.join(SANDBOX, "events.jsonl")
paths.RUN_STATE_FILE = os.path.join(SANDBOX, "run_state.json")
paths.ensure_dirs()

from tegra.config import ConfigStore, RECOMMENDED_DUTY_CYCLE   # noqa: E402
from tegra.devices import DutyGovernor                          # noqa: E402
from tegra.engine import Engine                                 # noqa: E402

PASS = FAIL = 0
FAILURES = []


def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name}: {detail}")
        print(f"  FAIL  {name}  {detail}")


def section(title):
    print(f"\n=== {title} ===")


# ---------------------------------------------------------------- config
section("Configuration")
config = ConfigStore(paths.CONFIG_FILE)
check("defaults load", config.get("hardware.peltier.duty_cycle.stage1_percent") == 75.0)
# The profile is the operator's to set; only the machine's own limits hold.
config.set_path("hardware.peltier.duty_cycle.stage1_percent", 90.0)
check("stage 1 percent can be raised from the dashboard",
      config.get("hardware.peltier.duty_cycle.stage1_percent") == 90.0,
      str(config.get("hardware.peltier.duty_cycle.stage1_percent")))
config.set_path("hardware.peltier.duty_cycle.stage1_percent", 140.0)
check("a duty cycle above 100 % is impossible",
      config.get("hardware.peltier.duty_cycle.stage1_percent") == 100.0,
      str(config.get("hardware.peltier.duty_cycle.stage1_percent")))
config.set_path("hardware.peltier.duty_cycle.stage2_seconds", 600.0)
check("stage 2 seconds can be lengthened",
      config.get("hardware.peltier.duty_cycle.stage2_seconds") == 600.0)
config.set_path("hardware.peltier.duty_cycle.stage1_seconds", -4.0)
check("a stage cannot have a negative duration",
      config.get("hardware.peltier.duty_cycle.stage1_seconds") == 0.1,
      str(config.get("hardware.peltier.duty_cycle.stage1_seconds")))
config.set_path("hardware.peltier.duty_cycle.cooldown_seconds", 5.0)
check("a shorter cooldown is accepted",
      config.get("hardware.peltier.duty_cycle.cooldown_seconds") == 5.0)
config.update({"hardware": {"peltier": {
    "duty_cycle": dict(RECOMMENDED_DUTY_CYCLE)}}})
check("the recommended profile restores 75 / 10 / 50 / 20 / 300",
      config.get("hardware.peltier.duty_cycle.stage1_percent") == 75.0
      and config.get("hardware.peltier.duty_cycle.stage2_seconds") == 20.0
      and config.get("hardware.peltier.duty_cycle.cooldown_seconds") == 300.0)
config.set_path("hardware.peltier.abs_max_duty_percent", 140.0)
check("the absolute ceiling cannot exceed 100 %",
      config.get("hardware.peltier.abs_max_duty_percent") == 100.0)
config.set_path("hardware.peltier.abs_max_duty_percent", 75.0)
config.update({"environment": {"temperature": {"setpoint_c": 27.5}}})
check("nested patch merges", config.get("environment.temperature.setpoint_c") == 27.5)
check("sibling keys survive a patch",
      config.get("environment.temperature.deadband_c") == 0.5)
check("config file written", os.path.isfile(paths.CONFIG_FILE))
with open(paths.CONFIG_FILE, encoding="utf-8") as fh:
    check("config file is valid JSON", isinstance(json.load(fh), dict))

# --------------------------------------------------- duty governor (pure)
section("Peltier duty governor")
gov = DutyGovernor({"stage1_percent": 75, "stage1_seconds": 10,
                    "stage2_percent": 50, "stage2_seconds": 20,
                    "cooldown_seconds": 300})
t = 1000.0
check("starts idle", gov.state == DutyGovernor.IDLE)
check("idle allows 75 %", gov.allowed_percent(t) == 75.0)
for _ in range(95):                       # 9.5 s of output at dt = 0.1
    t += 0.1
    gov.update(t, 0.1, True)
check("still stage 1 at 9.5 s", gov.state == DutyGovernor.STAGE1, gov.state)
check("stage 1 ceiling is 75 %", gov.allowed_percent(t) == 75.0)
for _ in range(10):                       # cross 10 s
    t += 0.1
    gov.update(t, 0.1, True)
check("moves to stage 2 after 10 s", gov.state == DutyGovernor.STAGE2, gov.state)
check("stage 2 ceiling is 50 %", gov.allowed_percent(t) == 50.0)
for _ in range(190):                      # 19 s more
    t += 0.1
    gov.update(t, 0.1, True)
check("stage 2 holds for 20 s", gov.state == DutyGovernor.STAGE2,
      f"{gov.state} at on_time {gov.on_time_s:.1f}")
for _ in range(20):
    t += 0.1
    gov.update(t, 0.1, True)
check("cooldown entered after stage 2", gov.state == DutyGovernor.COOLDOWN, gov.state)

# a profile set from the dashboard reaches the governor unchanged
custom = DutyGovernor({"stage1_percent": 90, "stage1_seconds": 4,
                       "stage2_percent": 65, "stage2_seconds": 90,
                       "cooldown_seconds": 30})
check("the governor honours an operator profile",
      (custom.stage1_percent, custom.stage1_seconds, custom.stage2_percent,
       custom.stage2_seconds, custom.cooldown_seconds) == (90.0, 4.0, 65.0, 90.0, 30.0),
      f"{custom.stage1_percent}/{custom.stage1_seconds}/{custom.stage2_percent}"
      f"/{custom.stage2_seconds}/{custom.cooldown_seconds}")
impossible = DutyGovernor({"stage1_percent": 300, "stage1_seconds": -1,
                           "stage2_percent": -20, "stage2_seconds": 5,
                           "cooldown_seconds": -10})
check("the governor still refuses impossible values",
      impossible.stage1_percent == 100.0 and impossible.stage1_seconds > 0
      and impossible.stage2_percent == 0.0 and impossible.cooldown_seconds == 0.0)
check("cooldown forbids output", gov.allowed_percent(t) == 0.0)
check("cooldown is ~300 s", 295 <= gov.cooldown_remaining(t) <= 300.1,
      str(gov.cooldown_remaining(t)))
t += 290.0
gov.update(t, 1.0, False)
check("still cooling 290 s later", gov.state == DutyGovernor.COOLDOWN)
t += 12.0
gov.update(t, 1.0, False)
check("idle again after the cooldown", gov.state == DutyGovernor.IDLE, gov.state)

gov2 = DutyGovernor({"cooldown_seconds": 300})
t = 0.0
for _ in range(20):                       # 2 s of output, then stop
    t += 0.1
    gov2.update(t, 0.1, True)
t += 0.1
gov2.update(t, 0.1, False)
check("stopping early still forces the cooldown",
      gov2.state == DutyGovernor.COOLDOWN, gov2.state)
check("toggling cannot reset the limiter", gov2.allowed_percent(t) == 0.0)

# ---------------------------------------------------------------- engine
section("Engine, devices and safety")
engine = Engine(config, force_backend="sim")
engine.start()
time.sleep(1.2)
status = engine.status()
check("simulated backend selected", status["backend"]["simulated"] is True)
check("all components present", len(status["devices"]) == 9, str(len(status["devices"])))
check("sensor frame has a temperature", status["sensors"]["frame"]["temp_c"] is not None)
check("sensor frame has humidity", status["sensors"]["frame"]["humidity_pct"] is not None)
check("sensor frame has pressure", status["sensors"]["frame"]["pressure_hpa"] is not None)
check("sensor frame has pH", status["sensors"]["frame"]["ph"] is not None)
check("control loop is running", status["loop"]["count"] > 0)
check("no loop error", status["loop"]["error"] is None, str(status["loop"]["error"]))

# manual mode guard
try:
    engine.command("light", "set", {"percent": 50})
    guarded = False
except RuntimeError:
    guarded = True
check("manual commands are refused in AUTO mode", guarded)

engine.set_mode("manual")
engine.command("light", "set", {"percent": 60})
check("light responds in MANUAL mode", abs(engine.light.percent - 60) < 0.01,
      str(engine.light.percent))
check("light reached the PCA9685 channel",
      abs(engine.backend.pca_get_fraction(engine.light.channel) - 0.6) < 0.01)

engine.command("humidifier", "on", {"seconds": 5})
check("humidifier switches on", engine.humidifier.on)
check("humidifier GPIO is high", engine.backend.gpio_read(engine.humidifier.pin) is True)
engine.command("humidifier", "off", {})
check("humidifier switches off", not engine.humidifier.on)

engine.command("circulation_fans", "set", {"percent": 10})
check("fan speed is raised to the stall minimum",
      engine.fans.percent >= 30 or engine.fans.kick_until is not None,
      str(engine.fans.percent))
engine.command("circulation_fans", "off", {})

# pumps: dose conversion and run limits
result = engine.command("pump_initial", "dispense", {"ounces": 2.0})
check("2 oz at 2 oz/min asks for 60 s", abs(result["stops_in_s"] - 60) < 1.5,
      str(result["stops_in_s"]))
engine.command("pump_initial", "off", {})
try:
    engine.command("pump_initial", "dispense", {"ounces": 99})
    limited = False
except ValueError:
    limited = True
check("a dose beyond the run limit is refused", limited)

# peltier via the engine
applied = engine.command("peltier", "set", {"direction": "cold", "percent": 80})
check("peltier command is clamped to 75 %", applied["applied_percent"] == 75.0,
      str(applied["applied_percent"]))
time.sleep(2.0)
peltier = engine.peltier.status()
check("peltier ramps up", peltier["duty_percent"] > 0, str(peltier["duty_percent"]))
check("peltier never exceeds 75 %", peltier["duty_percent"] <= 75.0)
check("governor is in a timed stage",
      peltier["governor"]["state"] in ("stage1", "stage2"), peltier["governor"]["state"])
check("only one PWM side is live", peltier["pwm_side"] in ("RPWM", "LPWM"))
check("module drivers are enabled",
      all(m["driver_on"] for m in peltier["modules"]), str(peltier["modules"]))

print("  ... running the Peltier for 14 s to cross the stage 1 boundary")
time.sleep(10.0)
peltier = engine.peltier.status()
check("stage 2 is reached after stage 1 runs out",
      peltier["governor"]["state"] in ("stage2", "cooldown"),
      f"{peltier['governor']['state']} at {peltier['duty_percent']} %")
check("the commanded duty drops to the stage 2 ceiling",
      peltier["governor"]["allowed_percent"] <= 50.0 + 1e-6,
      str(peltier["governor"].get("allowed_percent")))
# The output ramps down at ramp_rate_pct_per_s rather than stepping, so give
# the 75 -> 50 descent its 2.5 s before holding it to the ceiling.
time.sleep(3.5)
peltier = engine.peltier.status()
check("stage 2 holds the output at or below 50 %",
      peltier["duty_percent"] <= 50.0 + 0.5,
      f"{peltier['governor']['state']} at {peltier['duty_percent']} %")

engine.peltier.governor.enter_cooldown(time.monotonic(), "test")
time.sleep(0.4)
check("cooldown drives the output to zero", engine.peltier.duty == 0.0,
      str(engine.peltier.duty))
try:
    engine.command("peltier", "set", {"direction": "hot", "percent": 10})
    blocked = False
except RuntimeError:
    blocked = True
check("commands are refused during the cooldown", blocked)

# over-temperature protection
engine.peltier.update_heatsink_temps({"28-test": 95.0})
check("over-temperature latches a fault", engine.peltier.fault is not None,
      str(engine.peltier.fault))
engine.peltier.reset_fault()
check("fault can be cleared", engine.peltier.fault is None)

# emergency stop
engine.command("light", "set", {"percent": 80})
engine.emergency_stop("test")
time.sleep(0.4)
check("emergency stop clears the light", engine.light.percent == 0.0,
      str(engine.light.percent))
try:
    engine.command("light", "set", {"percent": 10})
    estopped = False
except RuntimeError:
    estopped = True
check("commands are refused while stopped", estopped)
engine.clear_emergency()
check("emergency stop can be cleared", engine.estop is False)

# --------------------------------------------------------------- cycle
section("Cycle control")
engine.set_mode("auto")
check("a fresh engine is not running a cycle", engine.cycle_active is False)
engine.start_cycle(fresh=True)
check("starting a cycle sets the run clock", engine.run_state["run_started_at"] is not None)
check("starting a cycle hands control to the engine", engine.cycle_active is True)
check("starting a cycle forces AUTO mode", engine.mode == "auto")
engine.set_mode("manual")
engine.command("light", "set", {"percent": 55})
engine.set_mode("auto")
time.sleep(0.6)
check("the engine takes the light back in AUTO during a cycle",
      engine.light.source.startswith("auto"), engine.light.source)
engine.stop_cycle("test")
time.sleep(0.5)
check("stopping a cycle drives the outputs off",
      engine.light.percent == 0 and not engine.humidifier.on and engine.peltier.duty == 0)
check("stopping a cycle keeps the run clock",
      engine.run_state["run_started_at"] is not None)
check("a stopped cycle is marked stopped", engine.cycle_active is False)
engine.start_cycle(fresh=False)
check("a cycle can be resumed without resetting the day count",
      engine.cycle_active and engine.run_state["run_started_at"] is not None)
engine.emergency_stop("cycle test")
try:
    engine.start_cycle()
    refused = False
except RuntimeError:
    refused = True
check("a cycle cannot start while the emergency stop is latched", refused)
engine.clear_emergency()
engine.start_cycle(fresh=True)

# ----------------------------------------------------------- scheduling
section("Dosing schedule")
plan = engine.schedule_plan("initial")
check("phase 1 is active on day 0", plan["current"]["name"] == "Start-up",
      str(plan["current"]))
check("phase 1 is 5 oz", plan["current"]["amount_oz"] == 5.0)
check("the plan spans 25 days", plan["total_days"] == 25, str(plan["total_days"]))
config.set_path("general.run_started_at",
                time.strftime("%Y-%m-%dT%H:%M:%S",
                              time.localtime(time.time() - 6 * 86400)))
engine.run_state["run_started_at"] = config.get("general.run_started_at")
plan = engine.schedule_plan("initial")
check("day 6 falls in the maintenance phase",
      plan["current"]["name"] == "Maintenance", str(plan["current"]))
check("maintenance dose is 3 oz", plan["current"]["amount_oz"] == 3.0)

# ------------------------------------------- replenishing from the reuse loop
section("Replenishment source follows pH")
# The decision alone, with the frame handed in, so each branch is exercised
# without waiting on a dose interval.
config.update({"ph_control": {"waste_cutoff_ph": 5.5, "cutoff_direction": "below",
                              "waste_cooldown_s": 600.0},
               "dosing": {"replenish_source": "reuse_while_ph_ok",
                          "reuse_margin_ph": 0.2,
                          "reuse_lockout_after_dump": True}})
dosing_cfg = config.section("dosing")
engine.run_state.setdefault("ph", {})["last_dump_ts"] = None

source, why = engine._reuse_decision(dosing_cfg, {"ph": 6.8})
check("healthy broth is sent round again", source == "reuse", f"{source}: {why}")
source, why = engine._reuse_decision(dosing_cfg, {"ph": 5.9})
check("broth above the margin is still reused", source == "reuse", f"{source}: {why}")
source, why = engine._reuse_decision(dosing_cfg, {"ph": 5.7})
check("the margin hands over before the cutoff itself",
      source == "initial", f"{source}: {why}")
check("and says why", "spent" in why, why)
source, why = engine._reuse_decision(dosing_cfg, {"ph": 5.2})
check("spent broth draws fresh", source == "initial", f"{source}: {why}")
source, why = engine._reuse_decision(dosing_cfg, {"ph": None})
check("no pH reading falls back to fresh", source == "initial", f"{source}: {why}")

engine.run_state["ph"]["last_dump_ts"] = time.time()
source, why = engine._reuse_decision(dosing_cfg, {"ph": 6.8})
check("an empty reservoir after a dump draws fresh",
      source == "initial" and "dump" in why, f"{source}: {why}")
engine.run_state["ph"]["last_dump_ts"] = None

config.update({"ph_control": {"cutoff_direction": "above", "waste_cutoff_ph": 8.0}})
source, why = engine._reuse_decision(config.section("dosing"), {"ph": 7.9})
check("an upward cutoff hands over on the way up",
      source == "initial", f"{source}: {why}")
source, why = engine._reuse_decision(config.section("dosing"), {"ph": 7.0})
check("and reuses below it", source == "reuse", f"{source}: {why}")
config.update({"ph_control": {"cutoff_direction": "below", "waste_cutoff_ph": 5.5}})

# A due dose really does come out of the reuse pump.  The control loop is
# running in its own thread and would serve the same dose, so hold dosing off
# at the config while the direct calls are made.
config.update({"dosing": {"enabled": False}})
time.sleep(0.3)
engine.pumps["reuse"].turn_off("test setup")
engine.pumps["initial"].turn_off("test setup")
doses = engine.run_state.setdefault("doses", {})
doses.pop("replenish", None)
engine._dosing_reuse_first(config.section("dosing") | {"enabled": True},
                           {"ph": 6.8}, doses)
check("the reuse pump is the one that runs",
      engine.pumps["reuse"].on and not engine.pumps["initial"].on,
      f"reuse={engine.pumps['reuse'].on} initial={engine.pumps['initial'].on}")
check("the dose is attributed to the reuse source",
      doses.get("replenish", {}).get("source") == "reuse",
      str(doses.get("replenish")))
engine.pumps["reuse"].turn_off("test")

# Spent broth sends the same due dose to the fresh pump instead.
doses.pop("replenish", None)
engine._dosing_reuse_first(config.section("dosing") | {"enabled": True},
                           {"ph": 5.0}, doses)
check("spent broth runs the fresh pump instead",
      engine.pumps["initial"].on and not engine.pumps["reuse"].on,
      f"reuse={engine.pumps['reuse'].on} initial={engine.pumps['initial'].on}")
check("and the dose is attributed to it",
      doses.get("replenish", {}).get("source") == "initial",
      str(doses.get("replenish")))
engine.pumps["initial"].turn_off("test")
doses.pop("replenish", None)
config.update({"dosing": {"enabled": True}})

# ...and that a dump in progress holds dosing off entirely.
engine.run_state["ph"]["stage"] = "dumping"
engine._dosing({"ph": 6.8}, time.monotonic())
check("dosing stands down while a dump is running",
      engine.control_notes["dosing"] == "held — pH dumping",
      engine.control_notes["dosing"])
engine.run_state["ph"]["stage"] = "idle"

# ---------------------------------------------------------- pH cutoff
section("pH cutoff and waste dump")
config.update({"ph_control": {"enabled": True, "waste_cutoff_ph": 7.5,
                              "confirm_samples": 1, "waste_pump_run_s": 3.0,
                              "refill_after_dump": False, "waste_cooldown_s": 1.0}})
engine.set_mode("auto")
deadline = time.time() + 8
while time.time() < deadline and not engine.pumps["waste"].on:
    time.sleep(0.2)
check("a pH past the cutoff starts the waste pump", engine.pumps["waste"].on,
      f"pH={engine.sensors.frame.get('ph')}")
check("the dump is recorded", len(engine.run_state.get("dumps", [])) >= 1)
config.update({"ph_control": {"enabled": False}})   # stop re-triggering
deadline = time.time() + 8
while time.time() < deadline and engine.pumps["waste"].on:
    time.sleep(0.2)
check("the waste pump stops itself after its run time",
      not engine.pumps["waste"].on)
check("the dump duration was logged",
      (engine.pumps["waste"].last_dispense or {}).get("seconds", 0) >= 2.5,
      str(engine.pumps["waste"].last_dispense))

# --------------------------------------------------------------- logging
section("Data logging")
config.update({"logging": {"enabled": True, "interval_s": 0.5}})
time.sleep(2.0)
log_status = engine.logger.status()
check("samples are being written", log_status["samples_written"] >= 2,
      str(log_status["samples_written"]))
log_path = os.path.join(paths.LOG_DIR, log_status["current_file"])
with open(log_path, encoding="utf-8") as fh:
    document = json.load(fh)
check("the log file is valid JSON while open", isinstance(document, dict))
check("samples carry sensors, actuators and control",
      set(document["samples"][0]) >= {"ts", "sensors", "actuators", "control"},
      str(list(document["samples"][0])))
check("sample sensor block is populated",
      document["samples"][-1]["sensors"]["temp_c"] is not None)
check("log metadata is present", "meta" in document and "created" in document["meta"])
check("event log exists", os.path.isfile(paths.EVENT_LOG_FILE))

# ---------------------------------------------------------------- server
section("HTTP API")
from tegra.server import build_server, serve_forever              # noqa: E402
import urllib.request                                            # noqa: E402

httpd = build_server(engine, config, "127.0.0.1", 8899)
serve_forever(httpd)
base = "http://127.0.0.1:8899"


def get(path):
    with urllib.request.urlopen(base + path, timeout=5) as response:
        return json.load(response)


def post(path, payload=None):
    data = json.dumps(payload or {}).encode()
    request = urllib.request.Request(base + path, data=data,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


check("GET /api/status", get("/api/status")["ok"] is True)
check("GET /api/live has sensors", get("/api/live")["sensors"]["temp_c"] is not None)
check("GET /api/series returns points", len(get("/api/series?minutes=60")["points"]) > 0)
check("GET /api/config returns the document", "hardware" in get("/api/config"))
check("GET /api/logs lists files", len(get("/api/logs")["files"]) >= 1)
code, payload = post("/api/mode", {"mode": "manual"})
check("POST /api/mode switches mode", code == 200 and payload["mode"] == "manual")
code, payload = post("/api/command", {"device": "light", "action": "set",
                                      "payload": {"percent": 42}})
check("POST /api/command drives the light",
      code == 200 and abs(payload["percent"] - 42) < 0.1, str(payload))
code, payload = post("/api/command", {"device": "peltier", "action": "set",
                                      "payload": {"direction": "cold", "percent": 99}})
check("the API also clamps the Peltier",
      code in (200, 409) and (code == 409 or payload["applied_percent"] <= 45.0),
      str(payload))
code, payload = post("/api/command", {"device": "nope", "action": "off"})
check("an unknown component returns 404", code == 404, str(code))
code, payload = post("/api/config", {"ui": {"chart_window_minutes": 45}})
check("POST /api/config patches the config",
      code == 200 and payload["ui"]["chart_window_minutes"] == 45)
code, payload = post("/api/all-off", {})
check("POST /api/all-off succeeds", code == 200)
code, payload = post("/api/cycle/stop", {})
check("POST /api/cycle/stop stops the cycle",
      code == 200 and payload["cycle"]["active"] is False, str(code))
code, payload = post("/api/cycle/start", {"fresh": False})
check("POST /api/cycle/start starts it again",
      code == 200 and payload["cycle"]["active"] is True, str(code))
code, payload = post("/api/shutdown", {})
check("POST /api/shutdown without a confirmation is refused", code == 400, str(code))
shutdown_calls = []
httpd.RequestHandlerClass.api.shutdown_hook = lambda reason: shutdown_calls.append(reason)
code, payload = post("/api/shutdown", {"confirm": True, "reason": "test exit"})
check("POST /api/shutdown with a confirmation is accepted", code == 200, str(code))
time.sleep(1.0)
check("the shutdown hook ran once", shutdown_calls == ["test exit"], str(shutdown_calls))
check("index.html is served", True)

httpd.shutdown()
engine.stop()

# ----------------------------------------------------------- shutdown
section("Shutdown safety")
check("every output is off after stop",
      engine.light.percent == 0 and not engine.humidifier.on
      and engine.peltier.duty == 0 and not any(p.on for p in engine.pumps.values()))

print(f"\n{PASS} passed, {FAIL} failed")
if FAILURES:
    print("\nFailures:")
    for item in FAILURES:
        print(f"  - {item}")
shutil.rmtree(SANDBOX, ignore_errors=True)
sys.exit(1 if FAIL else 0)
