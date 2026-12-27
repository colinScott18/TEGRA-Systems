#!/usr/bin/env python3
"""Log-file integrity tests: the JSON must stay valid across restarts.

Run:  python tests/test_logfile.py
"""

import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

SANDBOX = tempfile.mkdtemp(prefix="tegra-log-")
os.environ["TEGRA_DATA_DIR"] = SANDBOX

from tegra import paths                                      # noqa: E402
paths.DATA_DIR = SANDBOX
paths.LOG_DIR = os.path.join(SANDBOX, "logs")
paths.CONFIG_FILE = os.path.join(SANDBOX, "config.json")
paths.EVENT_LOG_FILE = os.path.join(SANDBOX, "events.jsonl")
paths.ensure_dirs()

from tegra.config import ConfigStore                          # noqa: E402
from tegra.datalog import DataLogger                          # noqa: E402

PASS = FAIL = 0


def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def sample(index: int) -> dict:
    """A sample shaped like the real one, with nested lists - the shape that
    broke an earlier end-of-file search."""
    return {
        "ts": 1700000000.0 + index,
        "iso": f"2026-12-27T00:00:{index:02d}",
        "sensors": {"temp_c": 20 + index * 0.1, "ph": 6.8, "heatsink": {}},
        "actuators": {"peltier": {"duty_percent": index,
                                  "modules": [{"number": 1, "driver_on": True},
                                              {"number": 2, "driver_on": False}]},
                      "pumps": {"initial": {"on": False}}},
        "control": {"mode": "auto", "notes": {"temperature": "within deadband"}},
    }


config = ConfigStore(paths.CONFIG_FILE)
config.update({"logging": {"enabled": True, "interval_s": 0.0001, "file_rotation": "single"}})

print("=== First session ===")
logger = DataLogger(config)
for i in range(5):
    logger.write(sample(i))
path = os.path.join(paths.LOG_DIR, "tegra-log.json")
with open(path, encoding="utf-8") as fh:
    document = json.load(fh)
check("file is valid JSON while still open", isinstance(document, dict))
check("five samples recorded", len(document["samples"]) == 5, str(len(document["samples"])))
logger.close()

print("=== Second session appends to the same file ===")
logger2 = DataLogger(config)
for i in range(5, 9):
    logger2.write(sample(i))
with open(path, encoding="utf-8") as fh:
    document = json.load(fh)
check("still valid JSON after a restart", isinstance(document, dict))
check("nine samples in total", len(document["samples"]) == 9, str(len(document["samples"])))
check("the first sample survived", document["samples"][0]["ts"] == 1700000000.0)
check("no sample was truncated",
      all(set(s) == {"ts", "iso", "sensors", "actuators", "control"} for s in document["samples"]))
check("sample order is preserved",
      [s["ts"] for s in document["samples"]] == [1700000000.0 + i for i in range(9)])
logger2.close()

print("=== Third session, pretty-printed ===")
config.update({"logging": {"pretty": True}})
logger3 = DataLogger(config)
logger3.write(sample(9))
with open(path, encoding="utf-8") as fh:
    document = json.load(fh)
check("valid JSON with pretty printing on", len(document["samples"]) == 10,
      str(len(document["samples"])))
logger3.close()

print("=== Damaged file recovery ===")
with open(path, "w", encoding="utf-8") as fh:
    fh.write('{"meta": {"x": 1}, "samples": [{"ts": 1, "broken"')
logger4 = DataLogger(config)
logger4.write(sample(99))
with open(path, encoding="utf-8") as fh:
    document = json.load(fh)
check("a damaged file is set aside and a fresh one started",
      len(document["samples"]) == 1 and document["samples"][0]["ts"] == 1700000099.0)
check("the damaged file is kept for inspection",
      any("damaged" in name for name in os.listdir(paths.LOG_DIR)),
      str(os.listdir(paths.LOG_DIR)))
logger4.close()

print(f"\n{PASS} passed, {FAIL} failed")
shutil.rmtree(SANDBOX, ignore_errors=True)
sys.exit(1 if FAIL else 0)
