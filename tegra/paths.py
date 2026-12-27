"""Filesystem layout, shared by every module.

Everything the application writes lives under DATA_DIR so a Raspberry Pi
install and a Windows test install behave identically.
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: Override with the TEGRA_DATA_DIR environment variable (useful for tests).
DATA_DIR = os.environ.get("TEGRA_DATA_DIR") or os.path.join(ROOT, "data")
LOG_DIR = os.path.join(DATA_DIR, "logs")
WEB_DIR = os.path.join(ROOT, "web")

CONFIG_FILE = os.path.join(DATA_DIR, "config.json")
PH_CAL_FILE = os.path.join(DATA_DIR, "ph_calibration.json")
EVENT_LOG_FILE = os.path.join(DATA_DIR, "events.jsonl")
RUN_STATE_FILE = os.path.join(DATA_DIR, "run_state.json")

IS_WINDOWS = sys.platform.startswith("win")


def ensure_dirs() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)
