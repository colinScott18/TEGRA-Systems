#!/usr/bin/env python3
"""
pH meter: DFRobot SEN0161 analog pH sensor -> ADS1115 (I2C) -> Raspberry Pi
===========================================================================

Two commands. Nothing reads continuously; the sensor is only sampled when you
run one of them.

    python3 ph_meter.py calibrate              # 2-point: pH 7.00 then pH 4.00 buffers
    python3 ph_meter.py calibrate --buffers 7 4 10    # 3-point
    python3 ph_meter.py read                   # one averaged pH reading
    python3 ph_meter.py read --samples 60      # longer average

NO third-party Python packages: talks to the ADS1115 directly over /dev/i2c-1.

Wiring
------
  ADS1115:   VDD -> 3V3, GND -> GND, SDA -> GPIO2, SCL -> GPIO3, ADDR -> GND (0x48)
             SEN0161 signal output ("Po") -> A0 (change ADS_CHANNEL if you use another)
  SEN0161:   powered from 5 V and GND. Its GROUND MUST BE COMMON with the ADS1115/Pi.
  The SEN0161 output tops out near 3 V, which is safe for an ADS1115 powered at
  3.3 V (inputs must stay below VDD + 0.3 V).
  I2C addresses on your bus: 0x40/0x70 PCA9685, 0x48 ADS1115, 0x76 BMP388.

How the conversion works
------------------------
  The board outputs a voltage that rises with pH, roughly pH = 3.5 x volts + offset
  (about 2 V at pH 7 with the offset pot at zero). The calibrate command measures
  your actual buffers and fits  pH = slope x volts + intercept  to them (least
  squares), so the pot position and the individual probe don't matter. The result
  is saved to ph_calibration.json next to this script and used by `read`.

Calibration tips
----------------
  * Use fresh pH 7.00 and pH 4.00 buffers (add pH 10.00 for 3-point).
  * Rinse the probe with distilled water and blot (don't wipe) between buffers.
  * Keep buffers and sample at a similar temperature. The probe's sensitivity
    changes about 3 % per 10 C away from the calibration temperature (the error
    grows the further the pH is from 7), and this script does NOT
    temperature-compensate.
  * Keep the glass bulb wet. Store the probe in storage solution, never in
    distilled water.
  * Recalibrate regularly (a month at most, sooner if readings drift).

Setup
-----
  sudo raspi-config -> Interface Options -> I2C -> enable
  sudo i2cdetect -y 1                                    # should show 48
"""

import argparse
import fcntl
import json
import os
import statistics
import sys
import time
from collections import deque
from datetime import datetime, timezone

# ============================================================================
# CONFIGURATION
# ============================================================================
I2C_BUS = 1
ADS_ADDRESS = 0x48
ADS_CHANNEL = 0                  # A0..A3, single-ended
ADS_FULL_SCALE_V = 4.096         # PGA setting used below (+/-4.096 V, 125 uV per step)

CAL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ph_calibration.json")
DEFAULT_BUFFERS = [7.0, 4.0]
CAL_MAX_AGE_DAYS = 30            # warn when the calibration is older than this

# Used only when there is no calibration file (NOT accurate, just a rough guess)
NOMINAL_SLOPE = 3.5              # pH per volt
NOMINAL_INTERCEPT = 0.0

READ_SAMPLES = 30                # samples averaged by `read`
SAMPLE_INTERVAL_S = 0.05

# Calibration: a buffer reading counts as settled when the last STABLE_WINDOW
# readings (each an average of a few samples, ~0.3 s apart) span <= STABLE_SPREAD_V.
STABLE_WINDOW = 8
STABLE_SPREAD_V = 0.004          # about 0.014 pH
STABLE_TIMEOUT_S = 180.0

SLOPE_OK_RANGE = (2.5, 4.5)      # pH per volt; healthy hardware gives about 3.5
MIN_VOLT_SPREAD = 0.05           # buffers must differ by at least this many volts
MAX_FIT_ERROR_PH = 0.15
# ============================================================================

I2C_SLAVE = 0x0703


class CalibrationAborted(Exception):
    pass


# ----------------------------------------------------------------------------
# ADS1115
# ----------------------------------------------------------------------------
class ADS1115:
    REG_CONVERSION = 0x00
    REG_CONFIG = 0x01

    def __init__(self, bus: int, address: int, channel: int) -> None:
        if channel not in (0, 1, 2, 3):
            raise ValueError("ADS_CHANNEL must be 0-3")
        self._fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        try:
            fcntl.ioctl(self._fd, I2C_SLAVE, address)
        except Exception:
            os.close(self._fd)
            raise
        # OS=1 (start), MUX=single-ended channel, PGA=+/-4.096 V, single-shot,
        # 128 SPS, comparator disabled.
        cfg = 0x8000 | ((0x4 + channel) << 12) | (0b001 << 9) | 0x0100 | (0b100 << 5) | 0x0003
        self._config = bytes([self.REG_CONFIG, cfg >> 8, cfg & 0xFF])

    def read_volts(self) -> float:
        os.write(self._fd, self._config)                      # start one conversion
        deadline = time.monotonic() + 0.5
        while True:
            os.write(self._fd, bytes([self.REG_CONFIG]))
            hi, _lo = os.read(self._fd, 2)
            if hi & 0x80:                                     # OS bit set = conversion done
                break
            if time.monotonic() > deadline:
                raise TimeoutError("ADS1115 conversion did not finish")
            time.sleep(0.002)
        os.write(self._fd, bytes([self.REG_CONVERSION]))
        hi, lo = os.read(self._fd, 2)
        raw = (hi << 8) | lo
        if raw & 0x8000:
            raw -= 0x10000
        return raw * ADS_FULL_SCALE_V / 32768.0

    def close(self) -> None:
        try:
            os.close(self._fd)
        except Exception:
            pass


def open_adc() -> ADS1115:
    try:
        adc = ADS1115(I2C_BUS, ADS_ADDRESS, ADS_CHANNEL)
        adc.read_volts()                                      # prove the chip answers
        return adc
    except FileNotFoundError:
        sys.exit(f"I2C bus /dev/i2c-{I2C_BUS} not found. Enable I2C in raspi-config and reboot.")
    except PermissionError:
        sys.exit("Permission denied on the I2C bus. Run with sudo, or add your user to the i2c group.")
    except OSError as exc:
        sys.exit(f"No ADS1115 answered at 0x{ADS_ADDRESS:02X} ({exc}).\n"
                 "Check: VDD -> 3V3, GND, SDA -> GPIO2, SCL -> GPIO3, ADDR -> GND.\n"
                 "Run `sudo i2cdetect -y 1`: you should see 48.")


# ----------------------------------------------------------------------------
# Sampling and maths
# ----------------------------------------------------------------------------
def quick_average(adc: ADS1115, n: int = 5) -> float:
    vals = []
    for _ in range(n):
        vals.append(adc.read_volts())
        time.sleep(0.02)
    return statistics.fmean(vals)


def sample(adc: ADS1115, n: int):
    """Return (trimmed mean volts, peak-to-peak spread in volts)."""
    vals = []
    for _ in range(n):
        vals.append(adc.read_volts())
        time.sleep(SAMPLE_INTERVAL_S)
    vals.sort()
    trim = len(vals) // 5                                     # drop the top and bottom 20 %
    core = vals[trim:len(vals) - trim] or vals
    return statistics.fmean(core), vals[-1] - vals[0]


def fit_line(points):
    """Least-squares fit of pH = slope * volts + intercept."""
    xs = [v for _, v in points]
    ys = [p for p, _ in points]
    if max(xs) - min(xs) < MIN_VOLT_SPREAD:
        raise ValueError("The buffers gave almost the same voltage "
                         f"(spread {max(xs) - min(xs):.3f} V). Check the probe, its cable and the wiring.")
    n = len(points)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return slope, my - slope * mx


def load_calibration():
    try:
        with open(CAL_FILE) as f:
            cal = json.load(f)
        float(cal["slope"]), float(cal["intercept"])
        return cal
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        print(f"Warning: {CAL_FILE} is damaged and was ignored. Run `calibrate` again.")
        return None


def save_calibration(cal: dict) -> None:
    tmp = CAL_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cal, f, indent=2)
    os.replace(tmp, CAL_FILE)


# ----------------------------------------------------------------------------
# calibrate
# ----------------------------------------------------------------------------
def wait_stable(adc: ADS1115, label: str) -> float:
    window = deque(maxlen=STABLE_WINDOW)
    start = time.monotonic()
    while True:
        window.append(quick_average(adc))
        full = len(window) == window.maxlen
        spread = max(window) - min(window)
        state = "settled" if full and spread <= STABLE_SPREAD_V else "settling..."
        print(f"\r  {label}: {window[-1]:.3f} V   spread {spread * 1000:5.1f} mV   {state}      ",
              end="", flush=True)
        if full and spread <= STABLE_SPREAD_V:
            print()
            return statistics.fmean(window)
        if time.monotonic() - start > STABLE_TIMEOUT_S:
            print()
            if input("  The reading has not settled. Use it anyway? [y/N] ").strip().lower() == "y":
                return statistics.fmean(window)
            raise CalibrationAborted()


def cmd_calibrate(args) -> int:
    buffers = args.buffers
    if len(buffers) < 2:
        sys.exit("Calibration needs at least two buffers, e.g. --buffers 7 4")
    if len(set(buffers)) != len(buffers):
        sys.exit("Each buffer pH must be different.")
    if any(not (0 <= b <= 14) for b in buffers):
        sys.exit("Buffer pH values must be between 0 and 14.")

    adc = open_adc()
    try:
        print(f"Calibrating with buffers: {', '.join(f'pH {b:.2f}' for b in buffers)}\n"
              "Nothing is saved until all points are done. Ctrl-C cancels.\n")
        points = []
        for ph in buffers:
            input(f"Rinse the probe, put it in the pH {ph:.2f} buffer, then press Enter... ")
            volts = wait_stable(adc, f"pH {ph:.2f}")
            points.append((ph, volts))
            print(f"  -> pH {ph:.2f} = {volts:.4f} V\n")
    except (KeyboardInterrupt, CalibrationAborted):
        print("\nCancelled. The existing calibration was not changed.")
        return 1
    finally:
        adc.close()

    try:
        slope, intercept = fit_line(points)
    except ValueError as exc:
        print(f"Calibration failed: {exc}\nThe existing calibration was not changed.")
        return 1

    max_err = max(abs(slope * v + intercept - p) for p, v in points)
    efficiency = NOMINAL_SLOPE / slope * 100 if slope > 0 else 0.0
    print(f"Fit: pH = {slope:.4f} x volts {'+' if intercept >= 0 else '-'} {abs(intercept):.4f}")
    print(f"Probe slope: {efficiency:.0f} % of ideal (healthy probes are roughly 90-105 %)")
    print(f"Largest fit error at the buffers: {max_err:.3f} pH")

    problems = []
    if not (SLOPE_OK_RANGE[0] <= slope <= SLOPE_OK_RANGE[1]):
        problems.append(f"slope {slope:.2f} pH/V is outside the expected {SLOPE_OK_RANGE[0]}-{SLOPE_OK_RANGE[1]} "
                        "(wrong buffer, buffers swapped, bad wiring, or a failing probe)")
    if max_err > MAX_FIT_ERROR_PH:
        problems.append(f"the buffers do not lie on a straight line (error {max_err:.2f} pH): "
                        "a buffer may be old or contaminated, or a reading did not settle")
    if problems:
        print("\nWARNING:\n  - " + "\n  - ".join(problems))
        if input("Save this calibration anyway? [y/N] ").strip().lower() != "y":
            print("Not saved. The existing calibration was not changed.")
            return 1

    save_calibration({
        "slope": slope,
        "intercept": intercept,
        "calibrated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "points": [{"ph": p, "volts": round(v, 5)} for p, v in points],
    })
    print(f"\nSaved to {CAL_FILE}")
    return 0


# ----------------------------------------------------------------------------
# read
# ----------------------------------------------------------------------------
def cmd_read(args) -> int:
    cal = load_calibration()
    if cal:
        slope, intercept = float(cal["slope"]), float(cal["intercept"])
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(cal["calibrated_at"])
            if age.days > CAL_MAX_AGE_DAYS:
                print(f"Note: the calibration is {age.days} days old. Consider running `calibrate`.")
        except (KeyError, ValueError):
            pass
    else:
        slope, intercept = NOMINAL_SLOPE, NOMINAL_INTERCEPT
        print("WARNING: no calibration found, using rough nominal values. "
              "Run `python3 ph_meter.py calibrate` for an accurate reading.\n")

    adc = open_adc()
    try:
        volts, spread = sample(adc, args.samples)
    finally:
        adc.close()

    ph = slope * volts + intercept
    print(f"pH: {ph:.2f}   ({volts:.3f} V)")

    if volts < 0.05:
        print("Warning: almost 0 V. The pH board may be unpowered (it needs 5 V), the signal wire "
              "may be on the wrong ADS1115 input, or the grounds are not shared.")
    elif volts > 3.3:
        print("Warning: the voltage is at the top of the measuring range, so this reading may be clipped.")
    if spread > 0.02:
        print(f"Warning: the reading was noisy (varied by {spread * 1000:.0f} mV). Let the probe settle "
              "and keep its cable away from the pumps, fans and Peltier wiring.")
    if not (0 <= ph <= 14):
        print("Warning: the value is outside pH 0-14. Check the calibration and the probe.")
    return 0


# ----------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="SEN0161 pH meter via ADS1115")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cal = sub.add_parser("calibrate", help="calibrate with pH buffer solutions")
    p_cal.add_argument("--buffers", nargs="+", type=float, default=DEFAULT_BUFFERS, metavar="PH",
                       help="buffer pH values in the order you will use them (default: 7 4)")
    p_cal.set_defaults(func=cmd_calibrate)

    p_read = sub.add_parser("read", help="take one pH reading")
    p_read.add_argument("--samples", type=int, default=READ_SAMPLES,
                        help=f"readings to average (default {READ_SAMPLES})")
    p_read.set_defaults(func=cmd_read)

    args = parser.parse_args()
    if args.command == "read" and args.samples < 5:
        parser.error("--samples must be at least 5")
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
