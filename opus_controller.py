"""
opus_controller.py

High-level driver for the Novanta / Laser Quantum opus 1064 + mpc6000 PSU.

Wire protocol: ASCII commands over RS-232, 19200 8N1, CR+LF terminator.
Command reference: opus 660/1064 product manual §"RS232 Port – Serial
Commands" (p. 15) and §"Front Panel Controls" (p. 12 — status messages).

Public API takes SI units at the boundary:
- power in Watts (laser speaks mW on the wire — converted here)
- temperatures in °C
- hours straight through

Diode current is in % of max (the only unit the laser exposes), so the
API uses `set_current_percent`, not `set_current_a`.

Lab unit serial: 6582697.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from opus_connection import OpusConnection, OpusConnectionError

logger = logging.getLogger(__name__)


class OpusProtocolError(Exception):
    """Raised when the laser response cannot be parsed or is unexpected."""


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class EmissionState(Enum):
    """Mirrors the four documented STATUS? responses (manual p. 12)."""

    KEYSWITCH_OFF = "keyswitch_off"      # "KEYSWITCH :OFF"   — keyswitch/interlock disabled
    ENABLE_TO_START = "enable_to_start"  # "ENABLE TO START" — ready, awaiting Enable button
    DISABLED = "disabled"                # "LASER DISABLED"  — disabled via RS-232 OFF
    EMITTING = "emitting"                # "LASER EMISSION"  — diode is on, laser is emitting
    UNKNOWN = "unknown"


class ControlMode(Enum):
    POWER = "power"
    CURRENT = "current"


# STATUS? token table. The manual (p. 12) documents the *long* forms
# ("LASER DISABLED" etc.); firmware MPC-E-1.1.02 on the lab unit (serial
# 6582697) returns *short* forms ("DISABLED"). We keep both — substring
# matching in get_emission_state checks each key, most-specific first.
#
# CONFIRMED on firmware MPC-E-1.1.02: "DISABLED".
# NOT YET OBSERVED on firmware (manual long-form kept as best guess):
# "ENABLE TO START", "LASER EMISSION", "KEYSWITCH :OFF". When the lab
# unit is exercised through those states, update the short forms here.
_STATUS_MAP: dict[str, EmissionState] = {
    # Manual long forms (kept as fallback)
    "KEYSWITCH :OFF": EmissionState.KEYSWITCH_OFF,
    "KEYSWITCH:OFF": EmissionState.KEYSWITCH_OFF,
    "ENABLE TO START": EmissionState.ENABLE_TO_START,
    "LASER DISABLED": EmissionState.DISABLED,
    "LASER EMISSION": EmissionState.EMITTING,
    # Firmware short forms (confirmed where noted above)
    "DISABLED": EmissionState.DISABLED,
}


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OpusSnapshot:
    """One coherent read of every monitored opus field."""

    emission_state: EmissionState
    interlock_ok: bool                       # derived from emission_state
    power_w: Optional[float]                 # measured output power, W
    head_temperature_c: Optional[float]      # LASTEMP?
    psu_temperature_c: Optional[float]       # PSUTEMP?
    operating_hours: Optional[float]         # TIMERS? "Time="
    laser_diode_hours: Optional[float]       # TIMERS? "Laser Time="


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _parse_first_number(text: str) -> float:
    """Extract the first decimal number from a response string.

    The manual doesn't pin down the exact response format for the numeric
    queries (e.g. POWER? might return "2800", "POWER=2800", "2800 mW"),
    so we accept any of them by pulling the first numeric token.
    """
    m = _NUMBER_RE.search(text)
    if m is None:
        raise OpusProtocolError(f"no number in response: {text!r}")
    return float(m.group())


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------


class OpusController:
    """High-level opus 1064 driver. Owns one OpusConnection."""

    POWER_MIN_W = 2.0
    POWER_MAX_W = 10.0
    CURRENT_MIN_PCT = 0.0
    CURRENT_MAX_PCT = 100.0

    def __init__(
        self,
        port: str,
        *,
        baud: int = 19200,
        timeout_s: float = 1.0,
    ) -> None:
        self._conn = OpusConnection(port, baud=baud, timeout_s=timeout_s)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def connect(self) -> None:
        self._conn.connect()

    def disconnect(self) -> None:
        self._conn.disconnect()

    def is_connected(self) -> bool:
        return self._conn.is_open()

    # ------------------------------------------------------------------
    # Emission control
    # ------------------------------------------------------------------

    def enable_emission(self) -> None:
        """Send `ON` — a necessary handshake, not a one-click start.

        On the bench unit (serial 6582697, green-spot dongle), RS-232
        `ON` by itself does NOT start emission from a not-emitting
        state — the front-panel Enable button must be physically
        pressed once. After `disable_emission` the button must be
        pressed again before this call has any effect. Poll
        `get_emission_state()` to confirm the actual transition.
        """
        self._conn.query("ON")

    def disable_emission(self) -> None:
        """Send `OFF`. Disables emission regardless of interlock state."""
        self._conn.query("OFF")

    def get_emission_state(self) -> EmissionState:
        """Query `STATUS?` and map the response to an EmissionState."""
        resp = self._conn.query("STATUS?").strip().upper()
        for key, state in _STATUS_MAP.items():
            if key in resp:
                return state
        logger.warning("unrecognised STATUS? response: %r", resp)
        return EmissionState.UNKNOWN

    def get_interlock_ok(self) -> bool:
        """True when the keyswitch + interlock chain is closed.

        Derived from `get_emission_state` — the laser exposes interlock
        state only through the STATUS? message, not as a separate query."""
        return self.get_emission_state() is not EmissionState.KEYSWITCH_OFF

    # ------------------------------------------------------------------
    # Control mode + setpoints
    # ------------------------------------------------------------------

    def set_control_mode(self, mode: ControlMode) -> None:
        """Switch between Power mode (constant output, feedback-stabilised)
        and Current mode (constant pump-diode current).

        There is no `CONTROL?` query in the manual; the active mode cannot
        be read back from the laser.
        """
        if mode is ControlMode.POWER:
            self._conn.query("CONTROL=POWER")
        elif mode is ControlMode.CURRENT:
            self._conn.query("CONTROL=CURRENT")
        else:
            raise ValueError(f"unknown control mode: {mode!r}")

    def set_power_w(self, watts: float) -> None:
        """Set output power in Watts. Switches to Power mode first so the
        call is atomic from the user's point of view.

        Wire command: `CONTROL=POWER` then `POWER=<mW>` (integer mW).
        """
        if not (self.POWER_MIN_W <= watts <= self.POWER_MAX_W):
            raise ValueError(
                f"power {watts} W outside opus 1064 range "
                f"[{self.POWER_MIN_W}, {self.POWER_MAX_W}] W"
            )
        self.set_control_mode(ControlMode.POWER)
        mw = int(round(watts * 1000.0))
        self._conn.query(f"POWER={mw}")

    def get_power_w(self) -> float:
        """Measured output power from the internal photodiode, in Watts.

        Wire command: `POWER?`. The laser reports mW; we convert.
        """
        resp = self._conn.query("POWER?")
        return _parse_first_number(resp) / 1000.0

    def set_current_percent(self, percent: float) -> None:
        """Set diode current as a percentage of maximum. Switches to
        Current mode first.

        Note (manual p. 15): a minimum % threshold is required to achieve
        emission; the threshold varies per unit and with selected power.
        """
        if not (self.CURRENT_MIN_PCT <= percent <= self.CURRENT_MAX_PCT):
            raise ValueError(
                f"current {percent}% outside [0, 100]"
            )
        self.set_control_mode(ControlMode.CURRENT)
        self._conn.query(f"CURRENT={int(round(percent))}")

    # ------------------------------------------------------------------
    # Temperatures
    # ------------------------------------------------------------------

    def get_head_temperature_c(self) -> float:
        """Laser-head temperature, °C. Wire command: `LASTEMP?`."""
        return _parse_first_number(self._conn.query("LASTEMP?"))

    def get_psu_temperature_c(self) -> float:
        """PSU (mpc6000) temperature, °C. Wire command: `PSUTEMP?`."""
        return _parse_first_number(self._conn.query("PSUTEMP?"))

    # ------------------------------------------------------------------
    # Timers + version
    # ------------------------------------------------------------------

    def get_timers(self) -> dict[str, float]:
        """Read every hour meter the firmware emits in one `TIMERS?` call.

        Returns whichever of these keys the firmware actually populates:
        ``total_hours`` (system powered — manual labels it "Time=";
        firmware MPC-E-1.1.02 labels it "PSU Time"), ``laser_hours``
        (diodes powered), ``laser_high_current_hours`` (diodes powered
        > 1 A). Missing keys are omitted, not zeroed, so callers can
        distinguish "firmware didn't send it" from "actually zero."

        Uses :meth:`OpusConnection.query_lines` (sleep-then-drain) so
        we get every line of a multi-line response without paying the
        full per-line read timeout when firmware sends fewer lines.
        """
        lines = self._conn.query_lines("TIMERS?")
        out: dict[str, float] = {}
        for line in lines:
            # Order matters: "Laser > 1A Time" must be checked before
            # "Laser Time" (substring), and any "Time"-bearing label
            # before the generic "Time" fallback.
            if "Laser > 1A Time" in line:
                out["laser_high_current_hours"] = _parse_first_number(line)
            elif "Laser Time" in line:
                out["laser_hours"] = _parse_first_number(line)
            elif "Time" in line:
                # Catches both manual's "Time=" and firmware's "PSU Time =".
                out["total_hours"] = _parse_first_number(line)
        return out

    def get_operating_hours(self) -> float:
        return self.get_timers().get("total_hours", 0.0)

    def get_laser_diode_hours(self) -> float:
        return self.get_timers().get("laser_hours", 0.0)

    def get_version(self) -> str:
        """Firmware version string. Returned verbatim, no parsing."""
        return self._conn.query("VERSION?")

    # ------------------------------------------------------------------
    # Persistent startup configuration (writes to flash via WRITE)
    # ------------------------------------------------------------------

    def set_startup_enabled(self, enabled: bool) -> None:
        """Whether the laser comes up emitting on next power-on.

        Commits to flash via WRITE — survives a power cycle. Treat this
        as a configuration change, not a runtime control.
        """
        self._conn.query(f"STEN={'YES' if enabled else 'NO'}")
        self._conn.query("WRITE")

    def set_startup_power_mw(self, mw: int) -> None:
        """Default startup power in mW. Commits to flash via WRITE."""
        self._conn.query(f"STPOW={int(mw)}")
        self._conn.query("WRITE")

    def recalibrate_actual_power_mw(self, external_meter_mw: float) -> None:
        """Send `ACTP=<mW>` then `WRITE` to recalibrate the APC feedback
        loop against an external power meter (manual p. 16).
        """
        self._conn.query(f"ACTP={int(round(external_meter_mw))}")
        self._conn.query("WRITE")

    # ------------------------------------------------------------------
    # Snapshot
    # ------------------------------------------------------------------

    def snapshot(self) -> OpusSnapshot:
        """One read of every monitored field. Per-field failures degrade
        to ``None`` so the GUI's Monitor tab doesn't crash on a transient
        bad read; direct callers see the original exception."""
        state = self._safe(self.get_emission_state, EmissionState.UNKNOWN)
        timers = self._safe(self.get_timers, {})
        interlock_ok = state not in (
            EmissionState.KEYSWITCH_OFF, EmissionState.UNKNOWN
        )
        return OpusSnapshot(
            emission_state=state,
            interlock_ok=interlock_ok,
            power_w=self._safe(self.get_power_w, None),
            head_temperature_c=self._safe(self.get_head_temperature_c, None),
            psu_temperature_c=self._safe(self.get_psu_temperature_c, None),
            operating_hours=timers.get("total_hours"),
            laser_diode_hours=timers.get("laser_hours"),
        )

    # ------------------------------------------------------------------
    # Raw escape hatch — for protocol exploration / future undocumented
    # commands.
    # ------------------------------------------------------------------

    def send_raw(self, command: str) -> None:
        self._conn.send_command(command)

    def query_raw(self, command: str, *, settle_s: float = 0.05) -> str:
        """Single-line raw query. Use ``query_raw_lines`` for commands
        whose response shape isn't known yet (e.g. probing TIMERS?)."""
        return self._conn.query(command, settle_s=settle_s)

    def query_raw_lines(
        self, command: str, *, settle_s: float = 0.15
    ) -> list[str]:
        """Multi-line raw query: send, wait for the firmware to emit
        everything it intends to send, return every non-empty line.
        This is what the GUI's raw console uses."""
        return self._conn.query_lines(command, settle_s=settle_s)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _safe(getter, fallback):
        try:
            return getter()
        except (OpusProtocolError, OpusConnectionError):
            return fallback