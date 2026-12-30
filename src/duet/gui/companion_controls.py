"""Desktop Companion controls and alerts."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from duet.companion.controls import FIND, MPRIS_REQUEST
from duet.companion.media import ACTION_FLAGS

if TYPE_CHECKING:
    from duet.desktop_runtime import DesktopRuntime
    from duet.gui.companion import CompanionPanel


def _state(device: dict | None, feature: str) -> dict | None:
    if not device or not device.get("paired") or not device.get("connected"):
        return None
    details = device.get("features", {}).get(feature, {})
    return (details.get("state") or {}) if details.get("enabled") else None


def _label(text: str) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class ControlsPanel(QScrollArea):
    def __init__(self, backend: DesktopRuntime) -> None:
        super().__init__()
        self._backend = backend
        self._device: dict | None = None
        self._player_rows: list[dict] = []
        self._player_device: str | None = None
        self.setWidgetResizable(True)
        self.setMinimumSize(0, 0)

        body = QWidget()
        self.setWidget(body)
        layout = QVBoxLayout(body)
        self.battery = _label("")
        layout.addWidget(self.battery)

        self.ring = QPushButton("Ring my phone")
        self.ring.clicked.connect(lambda: self._send("find", "ring"))
        layout.addWidget(self.ring, 0, Qt.AlignmentFlag.AlignLeft)

        self.media_status = _label("")
        layout.addWidget(self.media_status)
        players_row = QHBoxLayout()
        self.players = QComboBox()
        self.players.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.players.setMinimumContentsLength(7)
        self.players.setAccessibleName("Phone media player")
        self.players.currentIndexChanged.connect(self._update_media)
        players_row.addWidget(self.players, 1)
        self.refresh = QPushButton("Refresh players")
        self.refresh.clicked.connect(lambda: self._send("media", "refresh"))
        players_row.addWidget(self.refresh)
        layout.addLayout(players_row)

        self.playback = {}
        buttons = QHBoxLayout()
        for action in ACTION_FLAGS:
            button = QPushButton(action)
            button.clicked.connect(
                lambda checked=False, command=action: self._send(
                    "media", command, self.players.currentText()
                )
            )
            self.playback[action] = button
            buttons.addWidget(button)
        layout.addLayout(buttons)
        layout.addStretch(1)
        self.set_device(None)

    def _send(self, key: str, action: str, data: object = None) -> None:
        if _state(self._device, key) is not None:
            self._backend.companion_action(self._device["device_id"], key, action, data)

    def set_device(self, device: dict | None) -> None:
        self._device = device
        status = _state(device, "status")
        if not device or not device.get("connected"):
            battery_text = "Connect a paired phone to view its status."
        elif status is None:
            battery_text = "Enable Phone status in Device features."
        else:
            level = status.get("level")
            if level is None:
                battery_text = "Waiting for battery status."
            elif level < 0:
                battery_text = "This device has no battery."
            else:
                charging = "Charging" if status.get("charging") else "On battery"
                low = " | Low battery" if status.get("low") else ""
                battery_text = f"Battery {level}% | {charging}{low}"
        self.battery.setText(battery_text)

        caps = (device or {}).get("incoming_capabilities", ())
        self.ring.setEnabled(_state(device, "find") is not None and FIND in caps)
        media = _state(device, "media")
        media_available = media is not None and MPRIS_REQUEST in caps
        self.refresh.setEnabled(media_available)
        self.players.setEnabled(media_available)
        self._player_rows = media.get("players", []) if media_available else []
        self._sync_players((device or {}).get("device_id"))
        self._update_media()

    def _sync_players(self, device_id: str | None) -> None:
        names = [player["name"] for player in self._player_rows]
        current = [
            self.players.itemText(index) for index in range(self.players.count())
        ]
        if names == current and device_id == self._player_device:
            return
        selected = (
            self.players.currentText() if device_id == self._player_device else ""
        )
        self._player_device = device_id
        self.players.blockSignals(True)
        self.players.clear()
        self.players.addItems(names)
        if selected in names:
            self.players.setCurrentIndex(names.index(selected))
        self.players.blockSignals(False)

    def _update_media(self, *_args) -> None:
        index = self.players.currentIndex()
        player = self._player_rows[index] if index >= 0 else None
        for action, button in self.playback.items():
            button.setEnabled(
                self.players.isEnabled()
                and player is not None
                and player.get(ACTION_FLAGS[action], True)
            )
        media = _state(self._device, "media")
        if media is None:
            text = "Enable Media controls in Device features."
        elif player:
            playing = player.get("isPlaying")
            text = "Playing on phone" if playing else "Phone media controls"
        else:
            text = "No phone media player reported."
        if media is not None and not media.get("pc_media"):
            text += " PC playback control is unavailable."
        self.media_status.setText(text)


class DeviceAlerts(QObject):
    def __init__(self, panel: CompanionPanel, backend: DesktopRuntime) -> None:
        super().__init__(panel)
        self._panel = panel
        self._backend = backend
        self._notices: dict[str, int] = {}
        self._dismissed: set[tuple[str, int]] = set()
        self._current: tuple[str, int] | None = None
        self.dialog = QMessageBox(panel)
        self.dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.dialog.setIcon(QMessageBox.Icon.Information)
        self.dialog.setWindowTitle("Find my PC")
        self.dialog.setStandardButtons(QMessageBox.StandardButton.Close)
        self.dialog.setTextFormat(Qt.TextFormat.PlainText)
        self.dialog.finished.connect(self._dismiss)
        self.timer = QTimer(self)
        self.timer.setInterval(1500)
        self.timer.timeout.connect(QApplication.beep)

    def update(self, devices: list[dict]) -> None:
        active = {}
        opted_in = set()
        for device in devices:
            device_id = device["device_id"]
            status = _state(device, "status")
            if status is not None:
                opted_in.add(device_id)
                notice_id = status.get("notice_id")
                if notice_id is not None and self._notices.get(device_id) != notice_id:
                    self._notices[device_id] = notice_id
                    tray = getattr(self._panel.window(), "tray", None)
                    if tray is not None:
                        tray.showMessage(device["name"], status["notice"])
            find = _state(device, "find")
            if find and find.get("request_id") is not None:
                active[(device_id, find["request_id"])] = device["name"]
        self._notices = {
            device_id: value
            for device_id, value in self._notices.items()
            if device_id in opted_in
        }
        self._dismissed.intersection_update(active)
        if self._current in active:
            return
        self._current = next(
            (key for key in active if key not in self._dismissed), None
        )
        if self._current is None:
            self.timer.stop()
            self.dialog.hide()
            return
        self.dialog.setText(f"{active[self._current]} is looking for this PC.")
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
        QApplication.beep()
        self.timer.start()

    def _dismiss(self, _result: int) -> None:
        current, self._current = self._current, None
        self.timer.stop()
        if current is not None:
            self._dismissed.add(current)
            self._backend.companion_action(current[0], "find", "dismiss", current[1])


def register(panel: CompanionPanel, backend: DesktopRuntime) -> None:
    view = ControlsPanel(backend)
    alerts = DeviceAlerts(panel, backend)
    panel.add_feature_panel("Controls", view, on_device=view.set_device)
    panel.add_observer(alerts.update)
