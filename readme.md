# TEGRA Reactor control

A full control application for the bioreactor described by the scripts in
`Controllers/`: live dashboard, data logging to JSON, environment set points,
dosing schedules, a pH-driven waste cycle, a complete manual control panel, a
status report, and sensor configuration.

It runs on the Raspberry Pi against the real hardware and on Windows against a
built-in physical simulation, from the same code. **Only the Python standard
library is required** — no Flask, no pip wheels to build on the Pi.

---

## How you drive it

The engine owns every component by default. The normal way to run the reactor is:

1. set your parameters on **Environment** and **Schedules & pH**,
2. press **Start cycle**.

From then on the engine holds the temperature and humidity set points, cycles the
oxygen fan, drives the circulation fans and the photoperiod, runs the dosing
schedules and watches the pH cutoff — you do not switch anything on yourself.

You can still take over whenever you want:

| To do this | Go here |
|---|---|
| Drive one component by hand | **Manual control** → MANUAL mode |
| Leave the chamber to yourself but keep dosing and the pH cutoff | **Environment** → turn off *The engine holds these set points* |
| Turn off dosing, or the pH cutoff, on their own | **Schedules & pH** → the checkbox on each card |

With no cycle running nothing is driven: the engine keeps reading sensors, logging
and enforcing safety, and holds every output off. **Stop the cycle** keeps the run
clock, so *Resume this run* carries on at the same day number; **Start a new cycle**
restarts the clock at day 0. A cycle that was running when the process stopped
resumes when it starts again, so a power blip on the Pi does not leave the culture
unattended.

**Exit application** (bottom of the sidebar) asks for confirmation, then drives
every output off, stops the engine and ends the process — the same shutdown as
Ctrl-C in the console.

---

## Running it

```
python run.py                 auto-detect hardware, open the dashboard full screen
python run.py --sim           force the simulation (default on Windows)
python run.py --pi            force the real hardware backend
python run.py --windowed      normal window instead of kiosk / full screen
python run.py --no-browser    headless (service, SSH)
python run.py --port 8801     another port
python run.py --off           drive every output off and exit (use after a crash)
```

The dashboard opens full screen automatically: Chromium `--kiosk` on the Pi,
Chrome or Edge app mode on Windows. Closing the window leaves the reactor
running; the URL is printed on the console. `Ctrl-C` shuts the engine down and
drives every output off.

Tests (no hardware needed):

```
python tests/test_core.py        control engine, safety, API, scheduling
python tests/test_logfile.py     JSON log integrity across restarts
```

## Pages

| Page | What it is for |
|---|---|
| **Dashboard** | The cycle control, live tiles, four charts, logging interval and file controls, control summary, recent activity |
| **Environment** | Who controls the chamber, and every set point: temperature, humidity, oxygen cycling, circulation fans, photoperiod, and the run clock |
| **Schedules & pH** | Dosing phases per pump (e.g. 5 oz/day for 4 days, then 3 oz/day for 3 weeks), pump flow rates, and the pH cutoff that dumps the broth to waste |
| **Status report** | Every component: state, output, wiring, runtime, cycles, who commanded it, health; sensor/bus health, active alarms, and the command log |
| **Manual control** | Direct control of the Peltier (with the live duty governor), all three pumps (by seconds or by ounces), light (set or fade), fans, humidifier, heatsink fan and oxygen fan |
| **Sensors** | Enable/disable, offsets, smoothing, polling rates, alarm limits, DS18B20 heatsink IDs, pH calibration, wiring and hardware limits |
| **Data logs** | Logger state, retention, the list of log files with download links, and a preview of a sample |

## Safety rules the software enforces

These apply in **every** mode — the automatic engine and the manual page both
go through the same device objects, so neither can bypass them.

* **Peltier duty governor.** At most *stage 1* for its time, then at most
  *stage 2* for its time, then **off for the cooldown**, commissioned at
  **75 % for 10 s → 50 % for 20 s → off for 5 minutes**. The clock starts when
  output begins and keeps running while it is on; stopping early does *not*
  shorten the cooldown, so the limiter cannot be reset by toggling. The profile
  is yours to set — **Manual control → Duty governor** — and applies the moment
  you leave the field; *Restore the recommended profile* puts it back. Only the
  machine's own limits are fixed: a duty cycle is 0–100 % and a duration cannot
  be negative. The page says what a setting means, including when it goes above
  the `ABS_MAX_DUTY = 50` in `Controllers/peltier_controller.py`, or leaves the
  hot side too little time to shed heat. An absolute ceiling applies on top of
  both stages, and the supply-voltage cap and the DS18B20 over-temperature
  cut-out are unaffected by any of it.
* **Direction interlock.** Only one BTS7960 side is ever in PWM mode; both
  sides are driven low before the other starts, with a ramp and a dwell at zero
  before reversing.
* **Over-temperature.** A DS18B20 above the limit, or unreadable too many times
  in a row, latches a fault and forces the Peltier off.
* **Pump run limits.** Every pump stops itself at its maximum continuous run
  time; a dose in ounces that would exceed it is refused rather than truncated.
* **Humidifier limits.** Longest run and minimum rest between runs.
* **Fans fail safe ON**, Peltier and pumps fail safe OFF.
* **Emergency stop** (button, or `Shift+Esc`) drives everything off and latches.
* On exit, Ctrl-C, SIGTERM or a control-loop error, every output is driven off.

## Hardware map (from `Controllers/`)

| Device | Connection |
|---|---|
| Circulation fans A/B | PCA9685 ch 0, 1 (always driven together) |
| Initial / reuse / waste pumps | PCA9685 ch 4, 5, 6 → DRV8871 (full on/off) |
| Grow light | PCA9685 ch 15 → MOSFET |
| Peltier modules 1, 2 | sysfs PWM 25 kHz: LPWM GPIO12/18, RPWM GPIO13/19; enables GPIO5/6 and GPIO17/27 |
| Humidifier | GPIO23 |
| Peltier cooling fan | GPIO24 |
| Oxygen fan | GPIO25 |
| SHT40 | I²C 0x44 (temperature, humidity) |
| BMP388 | I²C 0x77/0x76 (pressure, temperature) |
| pH SEN0161 | ADS1115 0x48, channel A0 |
| Heatsink sensors | DS18B20 on 1-Wire (GPIO4) |

Every channel, pin and limit above is editable on the **Sensors** page and
stored in `data/config.json`.

## Data

Everything the app writes lives in `data/` (override with `TEGRA_DATA_DIR`):

```
data/config.json             the whole configuration
data/logs/tegra-YYYYMMDD.json   sample logs (daily by default)
data/events.jsonl            every command, fault and state change
data/run_state.json          run clock, dose history, waste dumps
data/ph_calibration.json     pH probe fit
```

A sample log file is a single JSON document:

```json
{
  "meta": { "reactor": "TEGRA Reactor", "created": "…", "interval_s": 10.0 },
  "samples": [
    { "ts": 1798376574.6, "iso": "…",
      "sensors":   { "temp_c": 24.5, "humidity_pct": 64.5, "pressure_hpa": 1013.0,
                     "ph": 6.8, "ph_volts": 1.94, "dew_point_c": 17.4,
                     "heatsink_max_c": null, "heatsink": {} },
      "actuators": { "peltier": { "direction": "hot", "duty_percent": 10,
                                  "governor_state": "stage2", "modules": [...] },
                     "circulation_fans_percent": 0, "light_percent": 80,
                     "humidifier_on": false, "peltier_fan_on": true,
                     "oxygen_fan_on": false, "pumps": {...} },
      "control":   { "mode": "auto", "estop": false, "run_day": 0.05,
                     "notes": { "temperature": "hot 10 % (error -1.20 C)", ... } } }
  ]
}
```

The closing `]}` is rewritten after every sample, so the file parses with
`json.load` at any moment — including after a power cut — and a later run
appends to it rather than overwriting it. Interval, rotation (daily / hourly /
by size / one file) and retention are set on the Dashboard and Data logs pages.

## Dosing schedules

A schedule is a list of phases measured from the run start (**Environment →
Start a new run**). The default initial-pump schedule is the example asked for:

| Phase | Days | Dose | Every |
|---|---|---|---|
| Start-up | 4 | 5 oz | 24 h |
| Maintenance | 21 | 3 oz | 24 h |

Ounces are converted to a run time with each pump's measured flow rate
(Schedules page) — run a pump for 60 s into a measuring cup once and enter the
result. The last phase can repeat indefinitely.

### Where a dose comes from — reuse first

In AUTO the schedule above says *how much and how often*; **pH says where it
comes from**. While the broth in the loop is still good it is sent back round
with the reuse pump, and fresh broth is drawn only when it is not. That is
*Schedules & pH → Where a replenishment comes from*, and it is the default.

A dose is served from the reuse pump unless one of these is true, in which case
the initial pump draws fresh:

* the pH has reached the **reuse margin** — `reuse_margin_ph` (default 0.2)
  short of the waste cutoff, so broth about to be dumped is not pumped back in
  first;
* there is **no pH reading** at all, the reading being the whole basis of the
  decision;
* a **waste dump has just happened**, which leaves the reuse reservoir empty —
  fresh is drawn until the dump cooldown has passed, so the reuse pump is never
  run dry.

With a cutoff of 5.5 and the default margin, that means reuse down to pH 5.7,
fresh below it, and a dump at 5.5. An upward cutoff works the same way
reversed. Whichever source the engine would use next is shown on the card, with
the reason, and every dose is logged with the source that served it.

Dosing also stands down entirely while a dump or refill is in progress, rather
than running a pump against it.

Set the selector to *run the initial and reuse schedules separately* for the
older behaviour, where each schedule runs on its own clock and pH decides only
when to dump.

## pH cutoff

When pH crosses the cutoff (default: at or below 5.5) for the configured number
of consecutive readings, the waste pump runs for a set time, optionally after
stopping the reuse pump, and the reactor is optionally refilled by the initial
pump. A rest time between dumps and a daily dump limit prevent it from looping.
The same cutoff is what the reuse decision above is measured against, so there
is one pH threshold in the system, not two.

## Raspberry Pi set-up

```bash
sudo raspi-config        # Interface Options → I2C → enable
sudo nano /boot/firmware/config.txt
#   dtoverlay=pwm-2chan
#   dtoverlay=w1-gpio
#   dtparam=audio=off
sudo reboot
sudo i2cdetect -y 1      # expect 40 (PCA9685), 44 (SHT40), 48 (ADS1115), 76/77 (BMP388)

# the SHT40 and BMP388 need the CircuitPython libraries, in a venv:
python3 -m venv ~/Downloads/TEGRA-Systems/env
~/Downloads/TEGRA-Systems/env/bin/pip install adafruit-blinka \
    adafruit-circuitpython-sht4x adafruit-circuitpython-bmp3xx

sudo /home/tegrasystems/Downloads/TEGRA-Systems/env/bin/python3 run.py    # root reaches /sys/class/pwm and pinctrl,
                                 # the venv reaches the sensor libraries
```

### Run it with the interpreter that has the sensor libraries

This trips everyone up once. Two separate requirements have to be met by the
*same* process: root, for `/sys/class/pwm` and `pinctrl`, and the
CircuitPython libraries, which live in whatever virtual environment they were
installed into — the same one the `Controllers/` scripts use.

`sudo python3 run.py` satisfies the first and fails the second: `sudo` runs
`/usr/bin/python3`, which cannot `import board`, and both the SHT40 and the
BMP388 report as unavailable. Give `sudo` the venv's interpreter by absolute
path instead — `sudo` does not read your `PATH`, so an activated venv is not
enough:

```bash
sudo /home/tegrasystems/Downloads/TEGRA-Systems/env/bin/python3 run.py
```

Check which interpreter has them with:

```bash
/home/tegrasystems/Downloads/TEGRA-Systems/env/bin/python3 -c "import board"      # must print nothing
```

Do not install them into the system python to get around this. On Pi OS
Bookworm and later PEP 668 blocks it, and `--break-system-packages` puts the
apt-managed packages at risk.

If a sensor library is missing, the startup banner says so and names the
interpreter that cannot import it, and **Status report → Sensors & buses**
shows the same message plus a `python` row with the running interpreter.

### The Peltier needs root — same as the Controllers scripts

`Controllers/peltier_controller.py` refuses to run unless it is root, because
`/sys/class/pwm` and `pinctrl` are root-only. This application works the same
way, so the normal way to run it on the Pi is:

```bash
sudo /home/tegrasystems/Downloads/TEGRA-Systems/env/bin/python3 run.py
```

Without root the Peltier faults with
`Permission denied: '/sys/class/pwm/pwmchip0/pwm1/enable'`. The application does
not refuse to start over it — sensors, logging, pumps, fans and the light keep
working — but it prints the problem at startup and **Status report → Sensors &
buses** shows `peltier_pwm` as failed, so you see it before anything calls for
cooling.

If you would rather not use root, install the udev rule and join the `gpio`
group instead:

```bash
sudo cp deploy/99-tegra-pwm.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
sudo usermod -aG gpio $USER        # then log out and back in
```

Exporting a PWM channel creates a new `pwmN` directory whose attributes stay
root-only until udev re-applies those permissions, so the application waits for
write access after an export and retries briefly rather than writing straight
away.

The chip is auto-detected as the first one reporting two channels, exactly as
the controller does. To pin it, set `hardware.peltier.pwm_chip` (for example
`"pwmchip0"`) — the same knob as `PWM_CHIP` at the top of
`Controllers/peltier_controller.py`.

Run it as a service and start the kiosk browser at login with the files in
`deploy/`. The systemd unit runs as root and points at the venv interpreter;
**check the two paths at the top of it against your Pi before enabling it** —
the project folder and that interpreter. `ExecStopPost`, which drives every
output off when the engine stops, needs a working interpreter just as much as
`ExecStart` does. If a sensor library is missing the rest of the app keeps
working and the Status page reports that sensor as unavailable.

## API

The dashboard is a thin client over a JSON API, so anything can be scripted:

```
GET  /api/status                full status report
GET  /api/live                  latest sample + device states
GET  /api/series?minutes=30     chart points
GET  /api/events?limit=200      command and event log
GET  /api/config                the whole configuration
POST /api/config                deep-merge patch
POST /api/mode                  {"mode": "auto" | "manual"}
POST /api/command               {"device": "...", "action": "...", "payload": {...}}
POST /api/estop  /api/estop/clear  /api/all-off
POST /api/cycle/start           {"fresh": true}   engine takes over; false resumes
POST /api/cycle/stop            {"reason": "..."} every output off, run clock kept
POST /api/shutdown              {"confirm": true} outputs off, then the process ends
POST /api/run/start  /api/run/reset
GET  /api/sensors/ph            one pH reading
POST /api/sensors/ph/calibrate  {"points": [{"ph": 7, "volts": 2.0}, …]}
GET  /api/logs                  log files;  /download/<file> to fetch one
```

Manual `/api/command` calls are refused while the engine is in AUTO mode, since
the engine would override them on its next cycle.
