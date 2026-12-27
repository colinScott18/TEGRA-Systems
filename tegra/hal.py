"""Hardware abstraction layer.

Two backends implement the same interface:

  * ``PiBackend``  - real hardware, using exactly the access methods proven in
    the scripts under ``Controllers/``: /dev/i2c-1 ioctl for the PCA9685 and
    ADS1115, ``pinctrl`` for plain GPIO, /sys/class/pwm for the Peltier PWM,
    /sys/bus/w1 for DS18B20, and Adafruit CircuitPython for SHT40/BMP388 when
    those libraries are installed.
  * ``SimBackend`` - a physical simulation used on Windows (or on a Pi with
    ``--sim``) so the whole application can be exercised without hardware.

Nothing above this layer touches a device file.
"""

import errno
import glob
import math
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Sequence

from . import paths

try:                                   # POSIX only; absent on Windows
    import fcntl
except ImportError:                    # pragma: no cover - Windows test host
    fcntl = None                       # type: ignore[assignment]

I2C_SLAVE = 0x0703
MODE1, MODE2, PRESCALE, LED0_ON_L = 0x00, 0x01, 0xFE, 0x06


# ===========================================================================
# Interface
# ===========================================================================
class Backend:
    name = "base"
    simulated = True

    # --- PCA9685 (fans, pumps, light) ---
    def pca_set_fraction(self, channel: int, fraction: float) -> None:
        raise NotImplementedError

    def pca_set_group(self, channels: Sequence[int], fraction: float) -> None:
        for channel in channels:
            self.pca_set_fraction(channel, fraction)

    def pca_get_fraction(self, channel: int) -> float:
        raise NotImplementedError

    # --- plain GPIO (humidifier, peltier fan, oxygen fan) ---
    def gpio_write(self, pin: int, high: bool) -> None:
        raise NotImplementedError

    def gpio_read(self, pin: int) -> bool:
        raise NotImplementedError

    def gpio_pwm_function(self, pin: int) -> None:
        raise NotImplementedError

    # --- hardware PWM (Peltier) ---
    def pwm_setup(self, channel: int, frequency_hz: int) -> None:
        raise NotImplementedError

    def pwm_duty(self, channel: int, percent: float) -> None:
        raise NotImplementedError

    def pwm_disable(self, channel: int) -> None:
        raise NotImplementedError

    # --- sensors ---
    def read_sht40(self):
        """Return (temperature_c, humidity_pct) or raise."""
        raise NotImplementedError

    def read_bmp388(self):
        """Return (pressure_hpa, temperature_c, altitude_m_or_None) or raise."""
        raise NotImplementedError

    def read_ads_volts(self, address: int, channel: int, full_scale_v: float) -> float:
        raise NotImplementedError

    def read_ds18b20(self, sensor_id: str) -> float:
        raise NotImplementedError

    def list_ds18b20(self) -> List[str]:
        return []

    # --- lifecycle ---
    def configure(self, config: Dict) -> None:
        pass

    def health(self) -> Dict[str, Dict]:
        return {}

    def close(self) -> None:
        pass


# ===========================================================================
# Raspberry Pi backend
# ===========================================================================
class PiBackend(Backend):
    name = "raspberry-pi"
    simulated = False

    def __init__(self, config: Dict) -> None:
        if fcntl is None:
            raise RuntimeError("The Raspberry Pi backend needs POSIX fcntl; "
                               "use the simulation backend on Windows.")
        hw = config.get("hardware", {})
        self._lock = threading.RLock()
        self._bus = int(hw.get("i2c_bus", 1))
        self._pca_address = int(hw.get("pca9685_address", 0x40))
        self._pca_freq = int(hw.get("pca9685_frequency_hz", 1000))
        self._pca_fd: Optional[int] = None
        self._ads_fds: Dict[int, int] = {}
        self._tool = shutil.which("pinctrl") or shutil.which("raspi-gpio")
        self._pwm_chip: Optional[str] = None
        self._pwm_chip_name = (hw.get("peltier", {}) or {}).get("pwm_chip") or None
        self._pwm_period_ns: Dict[int, int] = {}
        self._pwm_ready = set()
        self._sht = None
        self._bmp = None
        self._errors: Dict[str, str] = {}
        self._shadow: Dict[int, float] = {}
        self._gpio_shadow: Dict[int, bool] = {}
        self.configure(config)

    # ------------------------------------------------------------ set-up
    def configure(self, config: Dict) -> None:
        hw = config.get("hardware", {})
        self._bus = int(hw.get("i2c_bus", 1))
        self._pca_address = int(hw.get("pca9685_address", 0x40))
        self._pca_freq = int(hw.get("pca9685_frequency_hz", 1000))
        self._init_pca()
        self._init_sensors(config)

    def _init_pca(self) -> None:
        try:
            if self._pca_fd is not None:
                os.close(self._pca_fd)
        except OSError:
            pass
        self._pca_fd = None
        try:
            fd = os.open(f"/dev/i2c-{self._bus}", os.O_RDWR)
            fcntl.ioctl(fd, I2C_SLAVE, self._pca_address)
            self._pca_fd = fd
            self._raw_write(MODE2, 0x04)
            self._ensure_frequency(self._pca_freq)
            self._errors.pop("pca9685", None)
        except Exception as exc:                                   # noqa: BLE001
            self._errors["pca9685"] = str(exc)

    @staticmethod
    def _library_hint(exc: Exception, *packages: str) -> str:
        """Name the interpreter in the message.

        Nearly every "sensor not initialised" on a working Pi is the same
        thing: the CircuitPython wheels are installed for one interpreter and
        the application is being run with another — typically because they
        were installed as the user, or into a venv, and the application is
        started with sudo.  Saying which python is missing what turns a
        mystery into a one-line fix.
        """
        names = " ".join(packages)
        return (f"{type(exc).__name__}: {exc}. "
                f"Not importable by {sys.executable}, which is running this "
                f"application. The Controllers scripts use a virtual "
                f"environment ('env', beside the project folder) that has "
                f"these libraries — start the dashboard with ITS python, "
                f"keeping the absolute path so sudo still finds it: "
                f"sudo /home/tegrasystems/Downloads/TEGRA-Systems/env/bin/python3 /path/to/run.py. "
                f"Installing into the system python instead "
                f"({sys.executable} -m pip install {names}) is blocked on "
                f"Pi OS Bookworm and later by PEP 668, and forcing past that "
                f"risks the apt-managed packages.")

    def _init_sensors(self, config: Dict) -> None:
        sensors = config.get("sensors", {})
        try:
            import board                                           # type: ignore
            i2c = board.I2C()
        except ImportError as exc:
            reason = self._library_hint(
                exc, "adafruit-blinka", "adafruit-circuitpython-sht4x",
                "adafruit-circuitpython-bmp3xx")
            # Both sensors hang off this import, so both must say why.
            self._errors["i2c_board"] = reason
            self._errors["sht40"] = reason
            self._errors["bmp388"] = reason
            return
        except Exception as exc:                                   # noqa: BLE001
            reason = (f"board.I2C() failed: {exc}. Is I2C enabled "
                      "(raspi-config → Interface Options → I2C)?")
            self._errors["i2c_board"] = reason
            self._errors["sht40"] = reason
            self._errors["bmp388"] = reason
            return
        self._errors.pop("i2c_board", None)
        if sensors.get("sht40", {}).get("enabled", True):
            try:
                import adafruit_sht4x                              # type: ignore
                for address in sensors["sht40"].get("addresses", [0x44]):
                    try:
                        sht = adafruit_sht4x.SHT4x(i2c, address=int(address))
                        sht.mode = adafruit_sht4x.Mode.NOHEAT_HIGHPRECISION
                        self._sht = sht
                        self._errors.pop("sht40", None)
                        break
                    except Exception as exc:                       # noqa: BLE001
                        tried = ", ".join(
                            f"0x{int(a):02X}"
                            for a in sensors["sht40"].get("addresses", [0x44]))
                        self._errors["sht40"] = (
                            f"no SHT40 answered at {tried}: {exc}")
            except ImportError as exc:
                self._errors["sht40"] = self._library_hint(
                    exc, "adafruit-circuitpython-sht4x")
            except Exception as exc:                               # noqa: BLE001
                self._errors["sht40"] = str(exc)
        if sensors.get("bmp388", {}).get("enabled", True):
            try:
                import adafruit_bmp3xx                             # type: ignore
                for address in sensors["bmp388"].get("addresses", [0x77, 0x76]):
                    try:
                        bmp = adafruit_bmp3xx.BMP3XX_I2C(i2c, address=int(address))
                        bmp.pressure_oversampling = 8
                        bmp.temperature_oversampling = 2
                        bmp.sea_level_pressure = float(
                            sensors["bmp388"].get("sea_level_hpa", 1013.25))
                        self._bmp = bmp
                        self._errors.pop("bmp388", None)
                        break
                    except Exception as exc:                       # noqa: BLE001
                        tried = ", ".join(
                            f"0x{int(a):02X}"
                            for a in sensors["bmp388"].get("addresses", [0x77, 0x76]))
                        self._errors["bmp388"] = (
                            f"no BMP388 answered at {tried}: {exc}")
            except ImportError as exc:
                self._errors["bmp388"] = self._library_hint(
                    exc, "adafruit-circuitpython-bmp3xx")
            except Exception as exc:                               # noqa: BLE001
                self._errors["bmp388"] = str(exc)

    # ------------------------------------------------------------ PCA9685
    def _raw_write(self, reg: int, *values: int) -> None:
        if self._pca_fd is None:
            raise RuntimeError("PCA9685 is not available")
        os.write(self._pca_fd, bytes([reg, *values]))

    def _raw_read(self, reg: int, count: int = 1) -> bytes:
        if self._pca_fd is None:
            raise RuntimeError("PCA9685 is not available")
        os.write(self._pca_fd, bytes([reg]))
        return os.read(self._pca_fd, count)

    def _ensure_frequency(self, freq_hz: int) -> None:
        prescale = max(3, min(255, int(round(25_000_000 / (4096 * freq_hz))) - 1))
        if self._raw_read(PRESCALE)[0] == prescale and (self._raw_read(MODE1)[0] & 0x30) == 0x20:
            return                      # already configured; do not glitch outputs
        self._raw_write(MODE1, 0x10)
        self._raw_write(PRESCALE, prescale)
        self._raw_write(MODE1, 0x20)
        time.sleep(0.005)
        self._raw_write(MODE1, 0xA0)

    @staticmethod
    def _encode(fraction: float):
        fraction = max(0.0, min(1.0, float(fraction)))
        if fraction <= 0.0:
            return 0, 0x1000
        if fraction >= 1.0:
            return 0x1000, 0
        return 0, int(round(fraction * 4095))

    def pca_set_fraction(self, channel: int, fraction: float) -> None:
        with self._lock:
            on, off = self._encode(fraction)
            self._raw_write(LED0_ON_L + 4 * channel,
                            on & 0xFF, on >> 8, off & 0xFF, off >> 8)
            self._shadow[channel] = max(0.0, min(1.0, float(fraction)))

    def pca_set_group(self, channels: Sequence[int], fraction: float) -> None:
        """Write consecutive channels in one auto-incremented transaction."""
        with self._lock:
            on, off = self._encode(fraction)
            run: List[int] = []
            for channel in sorted(set(int(c) for c in channels)):
                if run and channel != run[-1] + 1:
                    self._write_run(run, on, off)
                    run = []
                run.append(channel)
            if run:
                self._write_run(run, on, off)
            for channel in channels:
                self._shadow[int(channel)] = max(0.0, min(1.0, float(fraction)))

    def _write_run(self, run: List[int], on: int, off: int) -> None:
        payload: List[int] = []
        for _ in run:
            payload += [on & 0xFF, on >> 8, off & 0xFF, off >> 8]
        self._raw_write(LED0_ON_L + 4 * run[0], *payload)

    def pca_get_fraction(self, channel: int) -> float:
        with self._lock:
            try:
                data = self._raw_read(LED0_ON_L + 4 * channel, 4)
            except Exception:                                      # noqa: BLE001
                return self._shadow.get(channel, 0.0)
            on = (data[1] << 8) | data[0]
            off = (data[3] << 8) | data[2]
            if off & 0x1000:
                return 0.0
            if on & 0x1000:
                return 1.0
            return ((off - on) % 4096) / 4096.0

    # --------------------------------------------------------------- GPIO
    def _pinctrl(self, *args: str) -> str:
        if not self._tool:
            raise RuntimeError("Neither 'pinctrl' nor 'raspi-gpio' was found")
        result = subprocess.run([self._tool, *args], capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"{self._tool} {' '.join(args)} failed: {result.stderr.strip() or 'try sudo'}")
        return result.stdout

    def gpio_write(self, pin: int, high: bool) -> None:
        self._pinctrl("set", str(pin), "op", "dh" if high else "dl")
        self._gpio_shadow[pin] = bool(high)

    def gpio_read(self, pin: int) -> bool:
        try:
            out = self._pinctrl("get", str(pin))
        except Exception:                                          # noqa: BLE001
            return self._gpio_shadow.get(pin, False)
        if re.search(r"\bip\b|func=INPUT", out):
            return False
        match = re.search(r"\|\s*(hi|lo)\b", out) or re.search(r"level=([01])", out)
        if not match:
            return self._gpio_shadow.get(pin, False)
        return match.group(1) in ("hi", "1")

    def gpio_pwm_function(self, pin: int) -> None:
        alt = {12: "a0", 13: "a0", 18: "a5", 19: "a5"}.get(pin)
        if alt is None:
            raise ValueError(f"GPIO{pin} is not a hardware PWM pin")
        self._pinctrl("set", str(pin), alt)

    # ------------------------------------------------------- hardware PWM
    def _find_chip(self) -> str:
        """Pick the PWM chip exactly as Controllers/peltier_controller.py does:
        an explicit override wins, otherwise the first chip reporting two
        channels, which is what 'dtoverlay=pwm-2chan' gives."""
        if self._pwm_chip:
            return self._pwm_chip
        if self._pwm_chip_name:                       # hardware.peltier.pwm_chip
            path = f"/sys/class/pwm/{self._pwm_chip_name}"
            if not os.path.isdir(path):
                raise RuntimeError(
                    f"PWM chip {self._pwm_chip_name} is not in /sys/class/pwm. "
                    "Clear hardware.peltier.pwm_chip to auto-detect it.")
            self._pwm_chip = path
            return path
        candidates = sorted(glob.glob("/sys/class/pwm/pwmchip*"))
        for exact in (True, False):
            for path in candidates:
                try:
                    with open(f"{path}/npwm", encoding="utf-8") as handle:
                        channels = int(handle.read().strip())
                except Exception:                                  # noqa: BLE001
                    continue
                if channels == 2 if exact else channels >= 2:
                    self._pwm_chip = path
                    return path
        raise RuntimeError(
            "No 2-channel PWM chip in /sys/class/pwm. Add 'dtoverlay=pwm-2chan' "
            "to /boot/firmware/config.txt and reboot.")

    PWM_PERMISSION_HELP = (
        "the PWM sysfs files are not writable by this user. Either run the "
        "application as root (sudo python run.py, or the systemd unit in "
        "deploy/), or install the udev rule: "
        "sudo cp deploy/99-tegra-pwm.rules /etc/udev/rules.d/ && "
        "sudo udevadm control --reload-rules && sudo udevadm trigger  "
        "(your user must also be in the 'gpio' group: "
        "sudo usermod -aG gpio $USER, then log out and back in)")

    @classmethod
    def _sysfs_write(cls, path: str, value, retries: int = 0) -> None:
        """Write a sysfs attribute, retrying while udev is still applying
        ownership to a freshly exported node, and explaining EACCES."""
        for attempt in range(retries + 1):
            try:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(str(value))
                return
            except PermissionError:
                if attempt < retries:
                    time.sleep(0.05)
                    continue
                raise PermissionError(
                    f"cannot write {path}: {cls.PWM_PERMISSION_HELP}") from None
            except OSError as exc:
                # EBUSY and EINVAL happen when a node is mid-configuration;
                # the period must be set before a non-zero duty cycle.
                if attempt < retries and exc.errno in (errno.EBUSY, errno.EINVAL):
                    time.sleep(0.05)
                    continue
                raise

    @staticmethod
    def _wait_writable(path: str, timeout_s: float = 3.0) -> bool:
        """A freshly exported PWM node exists before udev has chowned it to
        the gpio group, so presence is not enough: wait for write access."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if os.access(path, os.W_OK):
                return True
            time.sleep(0.05)
        return os.access(path, os.W_OK)

    def pwm_setup(self, channel: int, frequency_hz: int) -> None:
        chip = self._find_chip()
        pwm = f"{chip}/pwm{channel}"
        period_ns = int(round(1e9 / max(1, frequency_hz)))
        if not os.path.isdir(pwm):
            try:
                self._sysfs_write(f"{chip}/export", channel, retries=4)
            except PermissionError as exc:
                raise PermissionError(
                    f"cannot export PWM channel {channel}: "
                    f"{self.PWM_PERMISSION_HELP}") from exc
            for _ in range(100):
                if os.path.exists(f"{pwm}/enable"):
                    break
                time.sleep(0.02)
            else:
                raise RuntimeError(f"PWM channel {channel} did not appear after export")
        if not self._wait_writable(f"{pwm}/enable"):
            raise PermissionError(
                f"{pwm}/enable is not writable: {self.PWM_PERMISSION_HELP}")
        self._sysfs_write(f"{pwm}/enable", 0, retries=10)
        self._sysfs_write(f"{pwm}/duty_cycle", 0, retries=10)
        self._sysfs_write(f"{pwm}/period", period_ns, retries=10)
        self._sysfs_write(f"{pwm}/enable", 1, retries=10)
        self._pwm_period_ns[channel] = period_ns
        self._pwm_ready.add(channel)

    def pwm_duty(self, channel: int, percent: float) -> None:
        chip = self._find_chip()
        period = self._pwm_period_ns.get(channel)
        if period is None:
            raise RuntimeError(f"PWM channel {channel} was never set up")
        percent = max(0.0, min(100.0, float(percent)))
        self._sysfs_write(f"{chip}/pwm{channel}/duty_cycle",
                          int(period * percent / 100.0), retries=2)

    def pwm_disable(self, channel: int) -> None:
        try:
            chip = self._find_chip()
        except Exception:                                          # noqa: BLE001
            return
        pwm = f"{chip}/pwm{channel}"
        if os.path.isdir(pwm):
            try:
                self._sysfs_write(f"{pwm}/duty_cycle", 0)
                self._sysfs_write(f"{pwm}/enable", 0)
            except Exception:                                      # noqa: BLE001
                pass
        self._pwm_ready.discard(channel)

    # ------------------------------------------------------------ sensors
    def read_sht40(self):
        if self._sht is None:
            raise RuntimeError(self._errors.get("sht40", "SHT40 not initialised"))
        temperature, humidity = self._sht.measurements
        return float(temperature), float(humidity)

    def read_bmp388(self):
        if self._bmp is None:
            raise RuntimeError(self._errors.get("bmp388", "BMP388 not initialised"))
        pressure = float(self._bmp.pressure)
        temperature = float(self._bmp.temperature)
        altitude = None
        try:
            altitude = float(self._bmp.altitude)
        except Exception:                                          # noqa: BLE001
            altitude = None
        return pressure, temperature, altitude

    def _ads_fd(self, address: int) -> int:
        fd = self._ads_fds.get(address)
        if fd is None:
            fd = os.open(f"/dev/i2c-{self._bus}", os.O_RDWR)
            fcntl.ioctl(fd, I2C_SLAVE, address)
            self._ads_fds[address] = fd
        return fd

    def read_ads_volts(self, address: int, channel: int, full_scale_v: float) -> float:
        if channel not in (0, 1, 2, 3):
            raise ValueError("ADS channel must be 0-3")
        with self._lock:
            fd = self._ads_fd(address)
            cfg = (0x8000 | ((0x4 + channel) << 12) | (0b001 << 9) | 0x0100
                   | (0b100 << 5) | 0x0003)
            os.write(fd, bytes([0x01, cfg >> 8, cfg & 0xFF]))
            deadline = time.monotonic() + 0.5
            while True:
                os.write(fd, bytes([0x01]))
                hi, _lo = os.read(fd, 2)
                if hi & 0x80:
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError("ADS1115 conversion did not finish")
                time.sleep(0.002)
            os.write(fd, bytes([0x00]))
            hi, lo = os.read(fd, 2)
        raw = (hi << 8) | lo
        if raw & 0x8000:
            raw -= 0x10000
        return raw * float(full_scale_v) / 32768.0

    def read_ds18b20(self, sensor_id: str) -> float:
        with open(f"/sys/bus/w1/devices/{sensor_id}/w1_slave", encoding="utf-8") as handle:
            lines = handle.read().strip().splitlines()
        if len(lines) < 2 or not lines[0].endswith("YES"):
            raise IOError("CRC check failed")
        return int(lines[1].split("t=")[1]) / 1000.0

    def list_ds18b20(self) -> List[str]:
        return sorted(os.path.basename(p)
                      for p in glob.glob("/sys/bus/w1/devices/28-*"))

    # ---------------------------------------------------------- lifecycle
    def pwm_health(self) -> Dict:
        """Is the Peltier's hardware PWM usable *before* we try to drive it?
        A permission problem here is the difference between a working cooler
        and an emergency stop at the first call for cooling."""
        try:
            chip = self._find_chip()
        except Exception as exc:                                   # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        for channel in (0, 1):
            pwm = f"{chip}/pwm{channel}"
            target = f"{pwm}/enable" if os.path.isdir(pwm) else f"{chip}/export"
            if not os.access(target, os.W_OK):
                return {"ok": False,
                        "error": f"{target} is not writable: {self.PWM_PERMISSION_HELP}"}
        return {"ok": True, "error": None}

    def health(self) -> Dict[str, Dict]:
        return {
            "pca9685": {"ok": self._pca_fd is not None,
                        "error": self._errors.get("pca9685")},
            "sht40": {"ok": self._sht is not None, "error": self._errors.get("sht40")},
            "bmp388": {"ok": self._bmp is not None, "error": self._errors.get("bmp388")},
            "gpio_tool": {"ok": bool(self._tool), "error": None if self._tool
                          else "pinctrl/raspi-gpio missing"},
            "peltier_pwm": self.pwm_health(),
        }

    def close(self) -> None:
        for channel in (0, 1):
            self.pwm_disable(channel)
        try:
            if self._pca_fd is not None:
                os.close(self._pca_fd)
        except OSError:
            pass
        for fd in self._ads_fds.values():
            try:
                os.close(fd)
            except OSError:
                pass


# ===========================================================================
# Simulation backend
# ===========================================================================
class SimBackend(Backend):
    """A small lumped physical model of the reactor.

    It is deliberately coarse but behaves the right way round: the Peltier
    moves temperature, the humidifier raises humidity, the fans pull it back
    toward ambient, the pumps change the broth volume and its pH, and every
    reading carries a little noise.
    """

    name = "simulation"
    simulated = True

    AMBIENT_C = 22.0
    AMBIENT_RH = 45.0
    AMBIENT_HPA = 1013.0

    def __init__(self, config: Dict) -> None:
        self._lock = threading.RLock()
        self._channels: Dict[int, float] = {c: 0.0 for c in range(16)}
        self._gpio: Dict[int, bool] = {}
        self._pwm_duty: Dict[int, float] = {0: 0.0, 1: 0.0}
        self._pwm_enabled: Dict[int, bool] = {0: False, 1: False}
        self._pwm_pin_mode: Dict[int, str] = {}
        self._config = config
        self._temp = self.AMBIENT_C
        self._rh = self.AMBIENT_RH
        self._hpa = self.AMBIENT_HPA
        self._ph = 6.8
        self._volume_oz = 64.0
        self._heatsink = {1: self.AMBIENT_C, 2: self.AMBIENT_C}
        self._last = time.monotonic()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="sim-physics", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------- model
    def _channel_cfg(self) -> Dict[str, int]:
        return self._config.get("hardware", {}).get("channels", {})

    def _gpio_cfg(self) -> Dict[str, int]:
        return self._config.get("hardware", {}).get("gpio", {})

    def _loop(self) -> None:
        while not self._stop.wait(0.2):
            now = time.monotonic()
            with self._lock:
                # Clamp dt: if the host suspends or the thread is starved, a
                # huge step would make the integrator overshoot wildly.
                dt = min(1.0, max(0.0, now - self._last))
                self._last = now
                self._step(dt)

    def _step(self, dt: float) -> None:
        chans = self._channel_cfg()
        gpios = self._gpio_cfg()

        fan_pct = 100.0 * max(self._channels.get(int(chans.get("fan_a", 0)), 0.0),
                              self._channels.get(int(chans.get("fan_b", 1)), 0.0))
        humidifier = self._gpio.get(int(gpios.get("humidifier", 23)), False)
        peltier_fan = self._gpio.get(int(gpios.get("peltier_fan", 24)), False)
        oxygen_fan = self._gpio.get(int(gpios.get("oxygen_fan", 25)), False)

        # Peltier: channel duty with direction determined by which side is active.
        duty = 0.0
        direction = 0
        peltier = self._config.get("hardware", {}).get("peltier", {})
        cold_uses = peltier.get("cold_uses", "RPWM")
        rpwm_channel = 1 if 13 in peltier.get("rpwm_pins", [13, 19]) else 1
        lpwm_channel = 0
        for channel, side in ((rpwm_channel, "RPWM"), (lpwm_channel, "LPWM")):
            if self._pwm_enabled.get(channel) and self._pwm_duty.get(channel, 0.0) > 0:
                duty = self._pwm_duty[channel]
                direction = -1 if side == cold_uses else 1
        enabled_modules = sum(
            1 for module in peltier.get("modules", [])
            if self._gpio.get(int(module.get("r_en_pin", 0)), False))

        # Temperature: Peltier pumps heat, ambient leaks back, fans accelerate it.
        pump_w = direction * duty / 45.0 * 1.6 * max(1, enabled_modules) / 2.0
        leak = (self.AMBIENT_C - self._temp) * (0.02 + 0.0009 * fan_pct)
        self._temp += (pump_w * 0.35 + leak) * dt
        self._temp = max(-5.0, min(70.0, self._temp))

        # Heatsinks absorb the waste heat on the opposite face.
        for number in (1, 2):
            target = self.AMBIENT_C + abs(duty) * 0.55
            cooling = 0.08 if peltier_fan else 0.02
            self._heatsink[number] += ((target - self._heatsink[number]) * cooling) * dt
            self._heatsink[number] = max(self.AMBIENT_C - 5, min(90.0, self._heatsink[number]))

        # Humidity
        rh_target = self.AMBIENT_RH + (38.0 if humidifier else 0.0) - (0.12 * fan_pct) \
            - (6.0 if oxygen_fan else 0.0)
        self._rh += (rh_target - self._rh) * min(1.0, 0.06 * dt)
        self._rh = max(5.0, min(99.0, self._rh))

        # Pressure drifts slowly with a fan-driven component.
        self._hpa += ((self.AMBIENT_HPA + fan_pct * 0.004 - self._hpa) * 0.01
                      + random.uniform(-0.01, 0.01)) * dt

        # Liquid handling
        rates = self._config.get("dosing", {}).get("flow_rates_oz_per_min",
                                                   {"initial": 2.0, "reuse": 2.0, "waste": 3.0})
        initial_on = self._channels.get(int(chans.get("pump_initial", 4)), 0.0) > 0.5
        reuse_on = self._channels.get(int(chans.get("pump_reuse", 5)), 0.0) > 0.5
        waste_on = self._channels.get(int(chans.get("pump_waste", 6)), 0.0) > 0.5
        if initial_on:
            added = float(rates.get("initial", 2.0)) / 60.0 * dt
            total = self._volume_oz + added
            if total > 0:
                self._ph = (self._ph * self._volume_oz + 7.0 * added) / total
            self._volume_oz = min(160.0, total)
        if waste_on:
            self._volume_oz = max(0.0, self._volume_oz
                                  - float(rates.get("waste", 3.0)) / 60.0 * dt)
        if reuse_on:
            self._ph -= 0.0008 * dt          # recirculated broth acidifies faster
        # Biological acidification
        self._ph -= 0.00035 * dt
        self._ph = max(2.5, min(11.0, self._ph))

    # ------------------------------------------------------------ outputs
    def pca_set_fraction(self, channel: int, fraction: float) -> None:
        with self._lock:
            self._channels[int(channel)] = max(0.0, min(1.0, float(fraction)))

    def pca_set_group(self, channels: Sequence[int], fraction: float) -> None:
        with self._lock:
            for channel in channels:
                self._channels[int(channel)] = max(0.0, min(1.0, float(fraction)))

    def pca_get_fraction(self, channel: int) -> float:
        with self._lock:
            return self._channels.get(int(channel), 0.0)

    def gpio_write(self, pin: int, high: bool) -> None:
        with self._lock:
            self._gpio[int(pin)] = bool(high)
            self._pwm_pin_mode[int(pin)] = "gpio"

    def gpio_read(self, pin: int) -> bool:
        with self._lock:
            return self._gpio.get(int(pin), False)

    def gpio_pwm_function(self, pin: int) -> None:
        with self._lock:
            self._pwm_pin_mode[int(pin)] = "pwm"

    def pwm_setup(self, channel: int, frequency_hz: int) -> None:
        with self._lock:
            self._pwm_enabled[int(channel)] = True
            self._pwm_duty[int(channel)] = 0.0

    def pwm_duty(self, channel: int, percent: float) -> None:
        with self._lock:
            self._pwm_duty[int(channel)] = max(0.0, min(100.0, float(percent)))

    def pwm_disable(self, channel: int) -> None:
        with self._lock:
            self._pwm_enabled[int(channel)] = False
            self._pwm_duty[int(channel)] = 0.0

    # ------------------------------------------------------------ sensors
    def read_sht40(self):
        with self._lock:
            return (self._temp + random.gauss(0, 0.05),
                    self._rh + random.gauss(0, 0.25))

    def read_bmp388(self):
        with self._lock:
            pressure = self._hpa + random.gauss(0, 0.03)
            temperature = self._temp + random.gauss(0, 0.08) + 0.3
            altitude = 44330.0 * (1.0 - (pressure / 1013.25) ** 0.1903)
            return pressure, temperature, altitude

    def read_ads_volts(self, address: int, channel: int, full_scale_v: float) -> float:
        with self._lock:
            # Inverse of pH = 3.5 * V, which is what the calibration fits.
            return self._ph / 3.5 + random.gauss(0, 0.0015)

    def read_ds18b20(self, sensor_id: str) -> float:
        with self._lock:
            number = 2 if sensor_id.endswith(("2", "b", "d", "f")) else 1
            return self._heatsink[number] + random.gauss(0, 0.05)

    def list_ds18b20(self) -> List[str]:
        return ["28-sim00000001", "28-sim00000002"]

    def configure(self, config: Dict) -> None:
        with self._lock:
            self._config = config

    def health(self) -> Dict[str, Dict]:
        return {
            "pca9685": {"ok": True, "error": None, "simulated": True},
            "sht40": {"ok": True, "error": None, "simulated": True},
            "bmp388": {"ok": True, "error": None, "simulated": True},
            "gpio_tool": {"ok": True, "error": None, "simulated": True},
            "peltier_pwm": {"ok": True, "error": None, "simulated": True},
        }

    def sim_state(self) -> Dict[str, float]:
        with self._lock:
            return {"temp_c": self._temp, "humidity_pct": self._rh,
                    "pressure_hpa": self._hpa, "ph": self._ph,
                    "volume_oz": self._volume_oz,
                    "heatsink1_c": self._heatsink[1], "heatsink2_c": self._heatsink[2]}

    def close(self) -> None:
        self._stop.set()


# ===========================================================================
def detect_backend(config: Dict, force: Optional[str] = None) -> Backend:
    """Choose a backend.  ``force`` may be 'sim' or 'pi'."""
    if force == "sim":
        return SimBackend(config)
    if force == "pi":
        return PiBackend(config)
    if paths.IS_WINDOWS or not os.path.exists("/dev/i2c-1"):
        return SimBackend(config)
    try:
        return PiBackend(config)
    except Exception:                                              # noqa: BLE001
        return SimBackend(config)


def is_raspberry_pi() -> bool:
    try:
        with open("/proc/device-tree/model", encoding="utf-8", errors="ignore") as handle:
            return "raspberry pi" in handle.read().lower()
    except OSError:
        return False
