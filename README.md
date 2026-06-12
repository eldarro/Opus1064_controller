# Opus 1064 Controller (legacy / prototype)

Standalone PyQt5 GUI and serial driver for the **Novanta / Laser Quantum
opus 1064 nm DPSS CW laser with mpc6000 PSU**. Engineered by Laser
Quantum, sold under the Novanta Photonics brand since 2017.

This package lives in `_legacy/` because it is a from-scratch prototype
in the style of the other migration-ready legacy controllers
(`_legacy/SR530_controller/`, `_legacy/GWINSTEKAFG2225_controller/`).
Once exercised on the real laser, it will be promoted to a formal
package under `drivers/opus_1064/` following the `drivers/edwards_tic/`
shape (`transport`, `exceptions`, `schema`, `driver`) and wired into the
proprioception store.

**Lab unit serial number:** 6582697.

---

## Status

**Working prototype.** Every documented serial command from the manual
is implemented and ready to test against the real laser. Untested on
hardware as of this commit — the manual's command set is the only
authority; some response formats (e.g. exactly how `POWER?` formats its
mW number) will be verified on first connect.

---

## Hardware setup

The opus is a two-piece system:

- **Laser head** (1.6 kg) sits on the optical table.
- **mpc6000 PSU** (red enclosure, front-panel OLED + rotary encoder +
  keyswitch + Enable button) is benchtop-mounted and connects to the
  head via the umbilical cable.
- **12 V DC source** powers the PSU (16 A minimum; centre pin positive;
  must not be referenced to mains ground — manual p. 6).

### Wiring required before RS-232 control will start the diode

From manual p. 14 ("RS232 Port – Functionality"):

> It is necessary to have the Interlock and Enable switches closed via
> the Control port in order to enable the laser, prior to controlling
> the laser through the RS232 port. Pins 1 and 4 of the Control port
> must be shorted together to allow maximum current to be set by the
> RS232 commands.

Minimum connections on the 9-pin Control port (manual p. 14):
- Pin 6 to Pin 5 (interlock close)
- Pin 3 to Pin 8 (enable switch close)
- Pin 1 to Pin 4 (5 V rail to diode-current-enable)

In practice this means the **green-spot Interlock Dongle** must be
fitted to the Control port, the **keyswitch turned to ON**, and the
**Enable button pressed once** (front panel) before any `ON` command
will produce emission. RS-232 `OFF` works regardless.

**Confirmed on the bench unit (serial 6582697, green-spot dongle):**
RS-232 `ON` is necessary but **not sufficient** to start emission.
From any not-currently-emitting state, the front-panel **Enable
button must be physically pressed once**, even if the RS-232 `ON`
has already been sent. After a RS-232 `OFF`, the button must be
pressed again before emission can resume — RS-232 `ON` by itself
will not wake a sleeping laser. The GUI's Control tab's "Enable
emission" button is therefore a *handshake* call; use the Monitor
tab's `emission_state` field to confirm whether the laser actually
transitioned to `EMITTING`.

### Serial port

- USB-to-RS-232 adapter on the host PC → mpc6000 RS-232 connector
  (DB-9: pin 2 TXD, pin 3 RXD, pin 5 GND)
- **19200 baud, 8 data bits, no parity, 1 stop bit, no handshake**
  (manual p. 14)
- Line terminator: **CR + LF** for both directions
- ≤ 3 m cable length for compliance; use optical isolation if longer

---

## Quick start

```bash
pip install -r requirements.txt
python opus_gui.py
```

Open the Connection tab, enter the COM port (e.g. `COM7`), click
Connect. The Monitor tab will start polling at 1 Hz (STATUS, POWER?,
LASTEMP?, PSUTEMP?, TIMERS?). Use the Control tab to toggle emission,
switch between Power and Current mode, and set the power or current
setpoint. The Connection tab's raw-command console is still useful for
persistent-setup commands (`STEN=YES`, `STPOW=2000`, `WRITE`,
`ACTP=<external meter reading>`, `WRITE`) and `VERSION?`.

---

## Driver API

```python
from opus_controller import OpusController, ControlMode

laser = OpusController("COM7")
laser.connect()

# Emission
laser.enable_emission()                # sends "ON"
state = laser.get_emission_state()     # EmissionState enum
ok = laser.get_interlock_ok()          # bool, derived from STATUS?

# Power / current
laser.set_power_w(5.0)                 # CONTROL=POWER + POWER=5000
print(laser.get_power_w())             # POWER? in W (manual mW → W)
laser.set_current_percent(60)          # CONTROL=CURRENT + CURRENT=60

# Monitoring
print(laser.get_head_temperature_c())  # LASTEMP?
print(laser.get_psu_temperature_c())   # PSUTEMP?
timers = laser.get_timers()            # TIMERS? — total/laser/laser>1A hours
print(laser.get_version())             # VERSION?

# Snapshot (1 read of every monitored field)
snap = laser.snapshot()
# snap is OpusSnapshot(emission_state, interlock_ok, power_w,
#                     head_temperature_c, psu_temperature_c,
#                     operating_hours, laser_diode_hours)

# Persistent setup (commits to flash via WRITE)
laser.set_startup_enabled(False)
laser.set_startup_power_mw(2000)
laser.recalibrate_actual_power_mw(2750.0)

laser.disconnect()
```

---

## GUI tabs

| Tab | Description |
|-----|-------------|
| **Connection** | COM port + baud; connect / disconnect; raw command console for arbitrary serial commands |
| **Control** | Emission ON / OFF; Power vs Current mode selector; power setpoint (W); current setpoint (% of max) |
| **Monitor** | Live 1 Hz readout: emission state, interlock, power (W), head + PSU temperature, system + diode hour meters |

---

## Command reference (from manual p. 15)

| Command | Function | Driver method |
|---------|----------|---------------|
| `ON` | Enable emission (subject to interlock + enable) | `enable_emission()` |
| `OFF` | Disable emission (regardless of interlock) | `disable_emission()` |
| `CONTROL=POWER` | Switch to Power mode | `set_control_mode(ControlMode.POWER)` |
| `CONTROL=CURRENT` | Switch to Current mode | `set_control_mode(ControlMode.CURRENT)` |
| `POWER=###` | Set output power in mW | `set_power_w(W)` (×1000 internally) |
| `POWER?` | Read measured power, mW | `get_power_w()` (÷1000 → W) |
| `CURRENT=###` | Set diode current, % of max | `set_current_percent(pct)` |
| `LASTEMP?` | Laser head temperature, °C | `get_head_temperature_c()` |
| `PSUTEMP?` | PSU temperature, °C | `get_psu_temperature_c()` |
| `STATUS?` | One of 4 status strings | `get_emission_state()` |
| `TIMERS?` | 3-line response with all hour meters | `get_timers()` |
| `VERSION?` | Firmware version | `get_version()` |
| `STEN=YES` / `NO` + `WRITE` | Default startup enable | `set_startup_enabled(bool)` |
| `STPOW=###` + `WRITE` | Default startup power, mW | `set_startup_power_mw(mw)` |
| `ACTP=###` + `WRITE` | Recalibrate APC against external meter | `recalibrate_actual_power_mw(mw)` |

Status strings (`STATUS?` response, manual p. 12):

| Response text | EmissionState |
|---------------|----------------|
| `KEYSWITCH :OFF` | `KEYSWITCH_OFF` |
| `ENABLE TO START` | `ENABLE_TO_START` |
| `LASER DISABLED` | `DISABLED` |
| `LASER EMISSION` | `EMITTING` |

---

## Firmware notes (lab unit, serial 6582697)

Tested against firmware **`MPC-E-1.1.02`** on COM8. The manual's command
list is accurate, but a few response shapes differ from the documented
examples — recorded here so the parser stays robust as firmware revs:

**Response formats observed:**

| Command | Response (firmware MPC-E-1.1.02) |
|---------|----------------------------------|
| `POWER?` | `0000.0mW` (fixed-width 4 digits + `.0mW` suffix) |
| `LASTEMP?` | `33.622C` (decimal + `C` suffix) |
| `PSUTEMP?` | `28.731C` (decimal + `C` suffix) |
| `STATUS?` | `DISABLED` (short form — see below) |
| `TIMERS?` | `PSU Time             =  029815.8 Hours` (first line; total line count TBD) |
| `VERSION?` | `MPC-E-1.1.02` |

`_parse_first_number` already handles all the numeric formats above
because it pulls the first decimal token from whatever text comes back.

**STATUS? short forms.** The manual lists the long forms `LASER
DISABLED`, `LASER EMISSION`, `ENABLE TO START`, `KEYSWITCH :OFF`. The
firmware on this unit actually returns the *short* forms — confirmed
`DISABLED` so far. The other three (most likely `EMISSION`,
`ENABLE TO START`, `KEYSWITCH :OFF` or `KEYSWITCH`) need to be
captured when the laser is cycled through those states. Both long and
short forms are in `_STATUS_MAP` in `opus_controller.py`; add the
short forms as they're observed.

**TIMERS? line count.** The manual specifies a 3-line response
(`Time=`, `Laser Time=`, `Laser > 1A Time=`). The raw console's first
test saw only one line (`PSU Time             =  029815.8 Hours`),
but the raw console at that point was reading exactly one CR+LF —
so we couldn't tell whether firmware emitted more. The raw console
now uses a sleep-then-drain read (`query_raw_lines`, 150 ms settle),
so the next `TIMERS?` test will show every line firmware emits.
`get_timers` uses the same multi-line read.

**Open follow-ups (worth one round of raw-console tests next time
you're at the laser):**

1. **Cycle through STATUS? states** so we can record the firmware's
   exact text for `EMISSION`, `ENABLE_TO_START`, and `KEYSWITCH_OFF`:
   - With keyswitch OFF: `STATUS?` → ?
   - With keyswitch ON, Enable not pressed: `STATUS?` → ?
   - After `ON` command, laser emitting: `STATUS?` → ?
2. **Re-run `TIMERS?`** with the updated raw console to see whether
   firmware emits 1 line or 3.

## Files

- `NOVT_Datasheet_opus.pdf` — opus product line datasheet (3 pp, marketing-level specs).
- `opus_with_mpc_6000_Novanta_Product_Manual_updated_20-04-22.pdf` — Novanta product manual for opus 660 / 1064 + mpc6000 (R-0155 rev 3, May 2024). Authoritative command reference on pages 14–15.
- `manual_extract.txt` — text extraction of the manual for grep-ability.
- `opus_connection.py` — serial transport (pyserial, thread-safe).
- `opus_controller.py` — high-level driver API.
- `opus_gui.py` — PyQt5 GUI.
- `requirements.txt` — pip dependencies.

---

## Promotion to `drivers/opus_1064/` (next step)

Once we've validated the prototype against the lab unit, the migration
path is:

1. Write a migration brief at
   `docs/communications/OPUS_1064_MIGRATION.md` (model: existing briefs
   in that directory).
2. Build the formal driver at
   `drivers/opus_1064/{transport,exceptions,schema,driver}.py` with
   tests, mirroring `drivers/edwards_tic/`. Status fields the schema
   should expose, modelled on `OpusSnapshot`:
   - `power_w` (FLOAT, WATT, refresh ~1 s)
   - `head_temperature_c` (FLOAT, KELVIN — convert in driver, refresh ~2 s)
   - `psu_temperature_c` (FLOAT, KELVIN, refresh ~2 s)
   - `emission_state` (ENUM, refresh ~0.5 s)
   - `interlock_ok` (BOOL, refresh ~0.5 s)
   - `operating_hours` (FLOAT, HOUR, refresh ~60 s)
   - `laser_diode_hours` (FLOAT, HOUR, refresh ~60 s)
3. Register in `examples/run_dashboard_full.py`. The opus is **Class 4**;
   `enable_emission` should be guarded under the interlock layer (rule
   TBD — likely "no emission unless beam dump is in place" or similar
   experiment-level constraint).
