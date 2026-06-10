"""
opus_gui.py

PyQt5 GUI for the Novanta / Laser Quantum opus 1064 prototype driver.

Run with:
    python opus_gui.py

Tabs:
- Connection: pick COM port + baud, connect / disconnect, send raw
  commands. The raw-command pane is still useful for exploring the
  manual's persistent-setup commands (STEN, STPOW, ACTP, WRITE) and
  for trying anything Novanta adds in a firmware update.
- Control: emission ON/OFF, control-mode (Power / Current) selector,
  power setpoint (W) and current setpoint (% of max). All wired to
  documented RS-232 commands.
- Monitor: 1 Hz polling of the laser snapshot — emission state,
  interlock, power, head/PSU temperatures, hour meters.
"""

from __future__ import annotations

import logging
import sys
import time

from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from opus_connection import OpusConnectionError
from opus_controller import (
    ControlMode,
    EmissionState,
    OpusController,
    OpusProtocolError,
    OpusSnapshot,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)


# ---------------------------------------------------------------------------
# Background polling thread
# ---------------------------------------------------------------------------


class _PollThread(QThread):
    snapshot_ready = pyqtSignal(object)  # OpusSnapshot
    error = pyqtSignal(str)

    def __init__(self, controller: OpusController, interval_ms: int = 1000):
        super().__init__()
        self._ctrl = controller
        self._interval_ms = max(200, interval_ms)
        self._running = False

    def set_interval(self, ms: int) -> None:
        self._interval_ms = max(200, ms)

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        self._running = True
        while self._running:
            t0 = time.time()
            try:
                snap = self._ctrl.snapshot()
                self.snapshot_ready.emit(snap)
            except OpusConnectionError as exc:
                self.error.emit(str(exc))
            elapsed_ms = (time.time() - t0) * 1000
            remaining_ms = max(0, self._interval_ms - elapsed_ms)
            self.msleep(int(remaining_ms))


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------


class OpusMainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Opus 1064 — Prototype Controller")
        self.resize(760, 620)

        self._ctrl: OpusController | None = None
        self._poll_thread: _PollThread | None = None

        tabs = QTabWidget()
        tabs.addTab(self._build_connection_tab(), "Connection")
        tabs.addTab(self._build_control_tab(), "Control")
        tabs.addTab(self._build_monitor_tab(), "Monitor")
        self.setCentralWidget(tabs)

    # ------------------------------------------------------------------
    # Connection tab
    # ------------------------------------------------------------------

    def _build_connection_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)

        form = QFormLayout()
        self._port_edit = QLineEdit("COM8")
        self._baud_spin = QSpinBox()
        self._baud_spin.setRange(1200, 921600)
        self._baud_spin.setValue(19200)
        form.addRow("COM port:", self._port_edit)
        form.addRow("Baud:", self._baud_spin)
        layout.addLayout(form)

        button_row = QHBoxLayout()
        self._connect_btn = QPushButton("Connect")
        self._disconnect_btn = QPushButton("Disconnect")
        self._disconnect_btn.setEnabled(False)
        self._connect_btn.clicked.connect(self._on_connect)
        self._disconnect_btn.clicked.connect(self._on_disconnect)
        button_row.addWidget(self._connect_btn)
        button_row.addWidget(self._disconnect_btn)
        layout.addLayout(button_row)

        raw_box = QGroupBox("Raw command console")
        raw_layout = QVBoxLayout(raw_box)
        raw_layout.addWidget(QLabel(
            "Send arbitrary RS-232 commands (terminator appended). "
            "Useful for VERSION?, persistent-setup writes "
            "(STEN=YES, STPOW=2000, WRITE), or future undocumented "
            "commands."
        ))
        raw_row = QHBoxLayout()
        self._raw_cmd_edit = QLineEdit()
        self._raw_cmd_edit.setPlaceholderText("e.g. VERSION? or POWER?")
        self._raw_send_btn = QPushButton("Send + Read")
        self._raw_send_btn.setEnabled(False)
        self._raw_send_btn.clicked.connect(self._on_raw_send)
        raw_row.addWidget(self._raw_cmd_edit)
        raw_row.addWidget(self._raw_send_btn)
        raw_layout.addLayout(raw_row)
        self._raw_log = QTextEdit()
        self._raw_log.setReadOnly(True)
        raw_layout.addWidget(self._raw_log)
        layout.addWidget(raw_box)

        return widget

    def _on_connect(self) -> None:
        port = self._port_edit.text().strip()
        baud = self._baud_spin.value()
        try:
            self._ctrl = OpusController(port, baud=baud)
            self._ctrl.connect()
        except OpusConnectionError as exc:
            QMessageBox.critical(self, "Connect failed", str(exc))
            self._ctrl = None
            return
        self._connect_btn.setEnabled(False)
        self._disconnect_btn.setEnabled(True)
        self._raw_send_btn.setEnabled(True)
        self._poll_thread = _PollThread(self._ctrl, interval_ms=1000)
        self._poll_thread.snapshot_ready.connect(self._on_snapshot)
        self._poll_thread.error.connect(self._on_poll_error)
        self._poll_thread.start()

    def _on_disconnect(self) -> None:
        if self._poll_thread is not None:
            self._poll_thread.stop()
            self._poll_thread.wait(2000)
            self._poll_thread = None
        if self._ctrl is not None:
            try:
                self._ctrl.disconnect()
            except OpusConnectionError as exc:
                QMessageBox.warning(self, "Disconnect warning", str(exc))
            self._ctrl = None
        self._connect_btn.setEnabled(True)
        self._disconnect_btn.setEnabled(False)
        self._raw_send_btn.setEnabled(False)

    def _on_raw_send(self) -> None:
        if self._ctrl is None:
            return
        cmd = self._raw_cmd_edit.text().strip()
        if not cmd:
            return
        self._raw_log.append(f">>> {cmd}")
        try:
            # Multi-line read so commands like TIMERS? (3 lines in the
            # manual) show their full response, not just the first row.
            lines = self._ctrl.query_raw_lines(cmd, settle_s=0.15)
        except OpusConnectionError as exc:
            self._raw_log.append(f"!!! {exc}")
            return
        if not lines:
            self._raw_log.append("<<< (no response)")
        else:
            for line in lines:
                self._raw_log.append(f"<<< {line}")

    # ------------------------------------------------------------------
    # Control tab
    # ------------------------------------------------------------------

    def _build_control_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)

        emission_box = QGroupBox("Emission")
        emission_layout = QHBoxLayout(emission_box)
        self._enable_btn = QPushButton("Enable emission (ON)")
        self._disable_btn = QPushButton("Disable emission (OFF)")
        self._enable_btn.clicked.connect(self._on_enable)
        self._disable_btn.clicked.connect(self._on_disable)
        emission_layout.addWidget(self._enable_btn)
        emission_layout.addWidget(self._disable_btn)
        layout.addWidget(emission_box)

        mode_box = QGroupBox("Control mode")
        mode_layout = QHBoxLayout(mode_box)
        self._mode_combo = QComboBox()
        self._mode_combo.addItem("Power (CONTROL=POWER)", ControlMode.POWER)
        self._mode_combo.addItem("Current (CONTROL=CURRENT)", ControlMode.CURRENT)
        self._set_mode_btn = QPushButton("Apply mode")
        self._set_mode_btn.clicked.connect(self._on_set_mode)
        mode_layout.addWidget(self._mode_combo)
        mode_layout.addWidget(self._set_mode_btn)
        layout.addWidget(mode_box)

        power_box = QGroupBox("Power setpoint (W)")
        power_layout = QHBoxLayout(power_box)
        self._power_setpoint = QDoubleSpinBox()
        self._power_setpoint.setRange(
            OpusController.POWER_MIN_W, OpusController.POWER_MAX_W
        )
        self._power_setpoint.setDecimals(2)
        self._power_setpoint.setSingleStep(0.1)
        self._power_setpoint.setValue(2.0)
        self._set_power_btn = QPushButton("Set (POWER=mW)")
        self._set_power_btn.clicked.connect(self._on_set_power)
        power_layout.addWidget(self._power_setpoint)
        power_layout.addWidget(self._set_power_btn)
        layout.addWidget(power_box)

        current_box = QGroupBox("Current setpoint (% of max)")
        current_layout = QHBoxLayout(current_box)
        self._current_setpoint = QDoubleSpinBox()
        self._current_setpoint.setRange(0.0, 100.0)
        self._current_setpoint.setDecimals(1)
        self._current_setpoint.setSingleStep(1.0)
        self._current_setpoint.setValue(50.0)
        self._set_current_btn = QPushButton("Set (CURRENT=%)")
        self._set_current_btn.clicked.connect(self._on_set_current)
        current_layout.addWidget(self._current_setpoint)
        current_layout.addWidget(self._set_current_btn)
        layout.addWidget(current_box)

        layout.addStretch(1)
        layout.addWidget(QLabel(
            "Note: the Control-port Interlock + Enable switches and pin "
            "1↔4 short must be in place before ON will start the diode "
            "(manual p. 14). The interlock state is shown on the "
            "Monitor tab."
        ))
        return widget

    def _on_enable(self) -> None:
        self._safe_call("enable_emission")

    def _on_disable(self) -> None:
        self._safe_call("disable_emission")

    def _on_set_mode(self) -> None:
        if self._ctrl is None:
            QMessageBox.information(self, "Not connected", "Connect first.")
            return
        mode = self._mode_combo.currentData()
        try:
            self._ctrl.set_control_mode(mode)
        except (OpusProtocolError, OpusConnectionError) as exc:
            QMessageBox.warning(self, "set_control_mode", str(exc))

    def _on_set_power(self) -> None:
        if self._ctrl is None:
            QMessageBox.information(self, "Not connected", "Connect first.")
            return
        try:
            self._ctrl.set_power_w(self._power_setpoint.value())
        except (ValueError, OpusProtocolError, OpusConnectionError) as exc:
            QMessageBox.warning(self, "set_power_w", str(exc))

    def _on_set_current(self) -> None:
        if self._ctrl is None:
            QMessageBox.information(self, "Not connected", "Connect first.")
            return
        try:
            self._ctrl.set_current_percent(self._current_setpoint.value())
        except (ValueError, OpusProtocolError, OpusConnectionError) as exc:
            QMessageBox.warning(self, "set_current_percent", str(exc))

    def _safe_call(self, method_name: str) -> None:
        if self._ctrl is None:
            QMessageBox.information(self, "Not connected", "Connect first.")
            return
        try:
            getattr(self._ctrl, method_name)()
        except (OpusProtocolError, OpusConnectionError) as exc:
            QMessageBox.warning(self, method_name, str(exc))

    # ------------------------------------------------------------------
    # Monitor tab
    # ------------------------------------------------------------------

    def _build_monitor_tab(self) -> QWidget:
        widget = QWidget()
        layout = QFormLayout(widget)
        self._lbl_emission = QLabel("—")
        self._lbl_interlock = QLabel("—")
        self._lbl_power_w = QLabel("—")
        self._lbl_head_temp = QLabel("—")
        self._lbl_psu_temp = QLabel("—")
        self._lbl_hours = QLabel("—")
        self._lbl_diode_hours = QLabel("—")
        layout.addRow("Emission state (STATUS?):", self._lbl_emission)
        layout.addRow("Interlock OK:", self._lbl_interlock)
        layout.addRow("Measured power (POWER?, W):", self._lbl_power_w)
        layout.addRow("Head temperature (LASTEMP?, °C):", self._lbl_head_temp)
        layout.addRow("PSU temperature (PSUTEMP?, °C):", self._lbl_psu_temp)
        layout.addRow("System hours (TIMERS? Time):", self._lbl_hours)
        layout.addRow("Diode hours (TIMERS? Laser Time):", self._lbl_diode_hours)

        self._poll_enabled = QCheckBox("Poll every 1 s")
        self._poll_enabled.setChecked(True)
        layout.addRow(self._poll_enabled)
        return widget

    def _on_snapshot(self, snap: OpusSnapshot) -> None:
        if not self._poll_enabled.isChecked():
            return
        self._lbl_emission.setText(snap.emission_state.value)
        self._lbl_interlock.setText("yes" if snap.interlock_ok else "no")
        self._lbl_power_w.setText(self._fmt(snap.power_w, "{:.3f}"))
        self._lbl_head_temp.setText(self._fmt(snap.head_temperature_c, "{:.2f}"))
        self._lbl_psu_temp.setText(self._fmt(snap.psu_temperature_c, "{:.2f}"))
        self._lbl_hours.setText(self._fmt(snap.operating_hours, "{:.1f}"))
        self._lbl_diode_hours.setText(self._fmt(snap.laser_diode_hours, "{:.1f}"))

    def _on_poll_error(self, msg: str) -> None:
        # Surface transient poll errors in the head-temp label so they're
        # visible without blocking the GUI with a modal dialog.
        self._lbl_head_temp.setText(f"poll error: {msg}")

    @staticmethod
    def _fmt(value: float | None, fmt: str) -> str:
        if value is None:
            return "—"
        return fmt.format(value)

    # ------------------------------------------------------------------
    # Window close
    # ------------------------------------------------------------------

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self._on_disconnect()
        super().closeEvent(event)


def main() -> None:
    app = QApplication(sys.argv)
    window = OpusMainWindow()
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()