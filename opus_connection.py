"""
opus_connection.py

Low-level serial transport for the Novanta / Laser Quantum opus 1064.
Protocol-agnostic — it knows how to send bytes and receive bytes; it does
not know any opus-specific commands. That belongs in opus_controller.py.

Defaults reflect the *most common* settings for opus-family lasers
(19200 8N1, CR+LF termination), but treat these as starting points to
verify against the operator manual, not as ground truth.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

import serial

logger = logging.getLogger(__name__)


DEFAULT_BAUD = 19200
DEFAULT_TIMEOUT_S = 1.0
DEFAULT_TERMINATOR = b"\r\n"


class OpusConnectionError(Exception):
    """Raised when the serial transport itself fails (open, read, write)."""


class OpusConnection:
    """Thread-safe pyserial wrapper.

    A single internal lock serialises every read/write/query, so the GUI's
    polling thread and the user's button clicks can share one connection
    without interleaving bytes mid-command.
    """

    def __init__(
        self,
        port: str,
        *,
        baud: int = DEFAULT_BAUD,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        terminator: bytes = DEFAULT_TERMINATOR,
    ) -> None:
        self._port = port
        self._baud = baud
        self._timeout_s = timeout_s
        self._terminator = terminator
        self._ser: Optional[serial.Serial] = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def connect(self) -> None:
        with self._lock:
            if self._ser is not None and self._ser.is_open:
                return
            try:
                self._ser = serial.Serial(
                    port=self._port,
                    baudrate=self._baud,
                    bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE,
                    stopbits=serial.STOPBITS_ONE,
                    timeout=self._timeout_s,
                )
            except serial.SerialException as exc:
                raise OpusConnectionError(
                    f"could not open {self._port} at {self._baud} baud: {exc}"
                ) from exc
            logger.info("opus connected on %s @ %d baud", self._port, self._baud)

    def disconnect(self) -> None:
        with self._lock:
            if self._ser is not None and self._ser.is_open:
                try:
                    self._ser.close()
                except serial.SerialException as exc:
                    logger.warning("error closing %s: %s", self._port, exc)
            self._ser = None
            logger.info("opus disconnected from %s", self._port)

    def is_open(self) -> bool:
        with self._lock:
            return self._ser is not None and self._ser.is_open

    # ------------------------------------------------------------------
    # Raw byte I/O — for the Connection-tab "send raw" feature and for
    # opus_controller methods to build commands on top of.
    # ------------------------------------------------------------------

    def write_raw(self, data: bytes) -> None:
        """Write bytes verbatim; no terminator appended."""
        with self._lock:
            self._require_open()
            assert self._ser is not None
            try:
                self._ser.write(data)
                self._ser.flush()
            except serial.SerialException as exc:
                raise OpusConnectionError(f"write failed: {exc}") from exc

    def read_until_terminator(self, *, max_bytes: int = 4096) -> bytes:
        """Read until the configured terminator or until timeout. Returns
        bytes up to and including the terminator (or whatever arrived
        before timeout)."""
        with self._lock:
            self._require_open()
            assert self._ser is not None
            try:
                data = self._ser.read_until(
                    expected=self._terminator, size=max_bytes
                )
            except serial.SerialException as exc:
                raise OpusConnectionError(f"read failed: {exc}") from exc
            return data

    def send_command(self, command: str) -> None:
        """Encode `command`, append the terminator, write."""
        payload = command.encode("ascii") + self._terminator
        self.write_raw(payload)

    def query(self, command: str, *, settle_s: float = 0.0) -> str:
        """Send a command, optionally settle, then read one terminated
        response. Returns the response stripped of its terminator and
        decoded as ASCII (errors='replace' so a stray non-ASCII byte
        doesn't take down the GUI)."""
        with self._lock:
            self.send_command(command)
            if settle_s > 0:
                time.sleep(settle_s)
            raw = self.read_until_terminator()
        if raw.endswith(self._terminator):
            raw = raw[: -len(self._terminator)]
        return raw.decode("ascii", errors="replace").strip()

    def read_pending(self, *, max_bytes: int = 4096) -> bytes:
        """Return everything currently in the input buffer without
        waiting. Empty bytes if nothing is queued. Used by
        :meth:`query_lines` to drain a multi-line response after the
        firmware has had time to emit it."""
        with self._lock:
            self._require_open()
            assert self._ser is not None
            try:
                available = min(self._ser.in_waiting, max_bytes)
                if available == 0:
                    return b""
                return self._ser.read(available)
            except serial.SerialException as exc:
                raise OpusConnectionError(f"read failed: {exc}") from exc

    def query_lines(
        self, command: str, *, settle_s: float = 0.15
    ) -> list[str]:
        """Send a command, wait ``settle_s`` for the firmware to enqueue
        its full response, then return every non-empty line.

        Use this for commands whose response shape is unknown or known
        to be multi-line (TIMERS? in the manual, anything new in
        firmware). For single-line responses ``query`` is faster and
        gives back a plain string.
        """
        with self._lock:
            self.send_command(command)
            time.sleep(settle_s)
            raw = self.read_pending()
        text = raw.decode("ascii", errors="replace")
        return [
            line.strip()
            for line in text.replace("\r", "\n").split("\n")
            if line.strip()
        ]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _require_open(self) -> None:
        if self._ser is None or not self._ser.is_open:
            raise OpusConnectionError(
                f"not connected (port {self._port}); call connect() first"
            )

    @property
    def port(self) -> str:
        return self._port

    @property
    def baud(self) -> int:
        return self._baud