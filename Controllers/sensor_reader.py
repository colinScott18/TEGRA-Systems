#!/usr/bin/env python3
"""
Sensor reader: SHT40 (temperature + humidity) and BMP388 (pressure + temperature)
==================================================================================

Both sensors share the Pi's I2C bus (GPIO2 = SDA, GPIO3 = SCL) with the PCA9685.
Their addresses do not clash:
    PCA9685  0x40
    SHT40    0x44
    BMP388   0x77 (0x76 if its SDO pin is tied to GND)

Install (inside your venv):
    pip install adafruit-circuitpython-sht4x adafruit-circuitpython-bmp3xx

Run:
    python3 sensor_reader.py

Each sensor is set up and read independently, so if one is missing or has a bad
read, the other keeps working.
"""

import sys
import time

import board

import adafruit_bmp3xx
import adafruit_sht4x

# ============================================================================
# CONFIGURATION
# ============================================================================
READ_INTERVAL_S = 1.0
SHT_ADDRESSES = (0x44, 0x45, 0x46)   # SHT40 variants use different addresses
BMP_ADDRESSES = (0x77, 0x76)     # tried in this order
SHOW_ALTITUDE = False            # estimate altitude from pressure
SEA_LEVEL_HPA = 1013.25          # set to your local sea-level pressure for a real altitude
# ============================================================================


def init_sht(i2c):
    last_exc = None
    for address in SHT_ADDRESSES:
        try:
            sht = adafruit_sht4x.SHT4x(i2c, address=address)
            sht.mode = adafruit_sht4x.Mode.NOHEAT_HIGHPRECISION
            print(f"SHT40 found at address 0x{address:02X}, serial number {hex(sht.serial_number)}, "
                  f"mode: {adafruit_sht4x.Mode.string[sht.mode]}")
            return sht
        except Exception as exc:
            last_exc = exc
    print("SHT40 not available (tried addresses "
          + ", ".join(f"0x{a:02X}" for a in SHT_ADDRESSES) + f"): {last_exc}")
    return None


def init_bmp(i2c):
    for address in BMP_ADDRESSES:
        try:
            bmp = adafruit_bmp3xx.BMP3XX_I2C(i2c, address=address)
            bmp.pressure_oversampling = 8
            bmp.temperature_oversampling = 2
            bmp.sea_level_pressure = SEA_LEVEL_HPA
            print(f"BMP388 found at address 0x{address:02X}")
            return bmp
        except Exception:
            continue
    print("BMP388 not available (tried addresses "
          + ", ".join(f"0x{a:02X}" for a in BMP_ADDRESSES) + ")")
    return None


def main() -> int:
    i2c = board.I2C()   # uses board.SCL and board.SDA
    sht = init_sht(i2c)
    bmp = init_bmp(i2c)

    if sht is None and bmp is None:
        print("\nNo sensors found. Check wiring and run: sudo i2cdetect -y 1")
        print("Expected addresses: 44 (SHT40) and 77 or 76 (BMP388).")
        return 1

    print("\nReading every %.1f s. Press Ctrl-C to stop.\n" % READ_INTERVAL_S)
    try:
        while True:
            sht_temp = humidity = bmp_temp = pressure = altitude = None

            if sht is not None:
                try:
                    sht_temp, humidity = sht.measurements
                except Exception as exc:
                    print(f"Temperature/humidity read failed: {exc}")

            if bmp is not None:
                try:
                    pressure = bmp.pressure
                    bmp_temp = bmp.temperature
                    if SHOW_ALTITUDE:
                        altitude = bmp.altitude
                except Exception as exc:
                    print(f"Pressure read failed: {exc}")

            # Temperature = average of both sensors; if only one is working, use that one.
            temps = [t for t in (sht_temp, bmp_temp) if t is not None]
            temperature = sum(temps) / len(temps) if temps else None

            parts = []
            if pressure is not None:
                parts.append(f"Pressure: {pressure:0.2f} hPa")
            if temperature is not None:
                parts.append(f"Temp: {temperature:0.1f} C")
            if humidity is not None:
                parts.append(f"Humidity: {humidity:0.1f} %")
            if altitude is not None:
                parts.append(f"Altitude: {altitude:0.1f} m")
            if parts:
                print("   ".join(parts))

            time.sleep(READ_INTERVAL_S)
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
