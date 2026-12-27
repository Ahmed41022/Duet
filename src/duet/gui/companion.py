"""Local Android companion controls for the desktop."""

from PySide6.QtCore import Qt, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)


def _label(text="", style=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setObjectName(style)
    return label


def _card(layout):
    frame = QFrame()
    frame.setObjectName("card")
    contents = QVBoxLayout(frame)
    contents.setContentsMargins(16, 14, 16, 14)
    contents.setSpacing(8)
    layout.addWidget(frame)
    return contents


def _device_status(device):
    if device["pairing"] == "inbound":
        return "Pairing request received"
    if device["pairing"] == "outbound":
        return "Waiting for phone approval"
    if device["paired"]:
        return "Connected" if device["connected"] else "Paired · Offline"
    return "Available to pair" if device["connected"] else "Unavailable"


class CompanionPanel(QWidget):
    """Display controller snapshots and issue user-selected actions."""

    def __init__(self, backend, parent=None):
        super().__init__(parent)
        self._backend = backend
        self._devices = []
        self._networks = []
        self._running = False
        self._pending = None
        self._command_error = ""
        self._feature_signature = None
        self._feature_dialog = None
        self._feature_views = []
        self._observers = []

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 14)
        root.setSpacing(10)
        setup = _card(root)
        header = QHBoxLayout()
        header.addWidget(_label("Android Companion", "section"), 1)
        self.status = _label("Discovery off", "status")
        header.addWidget(self.status)
        help_button = QPushButton("Setup and help")
        help_button.clicked.connect(self._show_help)
        header.addWidget(help_button)
        setup.addLayout(header)
        setup.addWidget(
            _label(
                "Open KDE Connect on Android and join the same trusted network.",
                "muted",
            )
        )
        form = QFormLayout()
        controls = QHBoxLayout()
        self.network = QComboBox()
        self.network.setAccessibleName("Android Companion network")
        self.network.addItem("Automatic", None)
        self.network.currentIndexChanged.connect(self._show_network_hint)
        controls.addWidget(self.network, 1)
        self.toggle = QPushButton("Start discovery")
        self.toggle.setObjectName("primary")
        self.toggle.clicked.connect(self._toggle_discovery)
        controls.addWidget(self.toggle)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(lambda: self._call("refresh"))
        controls.addWidget(self.refresh_button)
        form.addRow("Private network", controls)
        setup.addLayout(form)
        self.network_hint = _label(style="muted")
        setup.addWidget(self.network_hint)
        self.error = _label()
        self.error.setStyleSheet("color:#a53b46")
        setup.addWidget(self.error)

        body = QHBoxLayout()
        root.addLayout(body, 1)
        devices_column = QVBoxLayout()
        body.addLayout(devices_column, 2)
        devices_column.addWidget(_label("Devices", "section"))
        self.device_list = QListWidget()
        self.device_list.setAccessibleName("Android companion devices")
        self.device_list.currentRowChanged.connect(self._render_device)
        devices_column.addWidget(self.device_list, 1)
        self.empty = _label(style="muted")
        devices_column.addWidget(self.empty)

        details_column = QVBoxLayout()
        body.addLayout(details_column, 3)
        details = _card(details_column)
        self.device_name = _label("Select a device", "section")
        details.addWidget(self.device_name)
        self.device_status = _label(style="muted")
        details.addWidget(self.device_status)
        self.code = _label()
        self.code.setStyleSheet("font-weight:650;color:#3156df")
        details.addWidget(self.code)
        actions = QHBoxLayout()
        details.addLayout(actions)
        self._actions = {}
        for method, text, style in (
            ("request_pair", "Request pairing", "primary"),
            ("accept_pair", "Approve pairing", "primary"),
            ("reject_pair", "Reject", "danger"),
            ("unpair", "Unpair", "danger"),
        ):
            button = QPushButton(text)
            button.setObjectName(style)
            button.clicked.connect(
                lambda _checked=False, command=method: self._device_action(command)
            )
            actions.addWidget(button)
            self._actions[method] = button
        self.feature_settings = QPushButton("Manage device features")
        self.feature_settings.clicked.connect(self._show_feature_settings)
        actions.addWidget(self.feature_settings)
        self.feature_tabs = QTabWidget()
        self.feature_tabs.hide()
        details_column.addWidget(self.feature_tabs, 1)
        self.feature_tabs.setUsesScrollButtons(True)
        self._details_column = details_column
        root.addWidget(
            _label("On iPhone, use Browser Sharing for files and text.", "muted")
        )
        self._render_device()

    def add_feature_panel(self, title, widget, *, on_device=None):
        """Register a view for the selected paired device."""
        self.feature_tabs.addTab(widget, title)
        if on_device is not None:
            self._feature_views.append(on_device)

    def add_observer(self, callback):
        """Register a Qt-side observer for every device on each refresh."""
        self._observers.append(callback)

    def _call(self, command, *args):
        if self._pending is not None:
            return
        try:
            self._command_error = ""
            self._pending = getattr(self._backend, f"companion_{command}")(*args)
        except (OSError, ValueError, RuntimeError) as exc:
            self._command_error = str(exc)
        self._apply_controls()

    def _toggle_discovery(self):
        if self._running:
            self._call("stop")
        else:
            self._call("start", self.network.currentData())

    def _device_action(self, command):
        device = self._selected()
        if device:
            self._call(command, device["device_id"])

    def _selected(self):
        row = self.device_list.currentRow()
        return self._devices[row] if 0 <= row < len(self._devices) else None

    @Slot()
    def _show_network_hint(self):
        address = self.network.currentData()
        match = next(
            (network for network in self._networks if network["address"] == address),
            self._networks[0] if self._networks else None,
        )
        hint = (match.get("warning") if match else "No private network found.") or ""
        self.network_hint.setText(hint)
        self.network_hint.setVisible(bool(hint))

    def refresh(self, snapshot):
        if not snapshot:
            return
        if self._pending is not None and self._pending.done():
            try:
                self._pending.result()
            except Exception:
                self._command_error = "The companion operation could not finish."
            self._pending = None
        self._running = snapshot["running"]
        self.status.setText(
            f"Discovering on {snapshot['address']}"
            if self._running
            else "Discovery off"
        )
        self.toggle.setText("Stop discovery" if self._running else "Start discovery")
        networks = snapshot["networks"]
        if networks != self._networks:
            current = self.network.currentData()
            self._networks = networks
            self.network.blockSignals(True)
            self.network.clear()
            self.network.addItem("Automatic", None)
            for network in networks:
                address = network["address"]
                self.network.addItem(f"{network['name']} ({address})", address)
            self.network.setCurrentIndex(max(0, self.network.findData(current)))
            self.network.blockSignals(False)
        self._show_network_hint()
        error = self._command_error or snapshot.get("error") or ""
        self.error.setText(error)
        self.error.setVisible(bool(error))
        current = self._selected()
        identity = current["device_id"] if current else None
        devices = sorted(
            snapshot["devices"],
            key=lambda device: (
                device["pairing"] != "inbound",
                not device["paired"],
                device["name"].casefold(),
                device["device_id"],
            ),
        )

        def visible_rows(rows):
            return [
                (device["device_id"], device["name"], _device_status(device))
                for device in rows
            ]

        changed = visible_rows(self._devices) != visible_rows(devices)
        self._devices = devices
        if changed:
            self.device_list.blockSignals(True)
            self.device_list.clear()
            selected = 0
            for index, device in enumerate(devices):
                item = QListWidgetItem(f"{device['name']}\n{_device_status(device)}")
                self.device_list.addItem(item)
                if device["device_id"] == identity:
                    selected = index
            self.device_list.setCurrentRow(selected if devices else -1)
            self.device_list.blockSignals(False)
        self.empty.setVisible(not devices)
        self.empty.setText(
            "No devices found. Open KDE Connect and refresh both devices."
            if self._running
            else "Start discovery to see phones on this network."
        )
        self._render_device()
        for callback in self._observers:
            callback(devices)

    def _apply_controls(self):
        idle = self._pending is None
        self.toggle.setEnabled(idle and (self._running or bool(self._networks)))
        self.network.setEnabled(idle and not self._running)
        self.refresh_button.setEnabled(idle)
        for button in self._actions.values():
            button.setEnabled(idle)
        self.feature_settings.setEnabled(idle)

    @Slot()
    def _render_device(self):
        self._apply_controls()
        device = self._selected()
        paired = bool(device and device["paired"])
        connected = bool(device and device["connected"])
        pairing = device["pairing"] if device else None
        self.device_name.setText(device["name"] if device else "Select a device")
        status = _device_status(device) if device else ""
        if paired and not connected:
            status = "Paired · Offline. Duet reconnects when the phone returns."
        self.device_status.setText(status)
        self.device_status.setVisible(bool(status))
        code = device["verification_code"] if pairing else None
        guidance = ""
        if pairing:
            guidance = (
                f"Compare this code with KDE Connect on “{device['name']}”: {code}"
                if code
                else f"Check the request on “{device['name']}” before approving."
            )
        self.code.setText(guidance)
        self.code.setVisible(bool(guidance))
        self._actions["request_pair"].setVisible(
            connected and not paired and not pairing
        )
        self._actions["accept_pair"].setVisible(connected and pairing == "inbound")
        self._actions["reject_pair"].setVisible(bool(pairing))
        self._actions["reject_pair"].setText(
            "Cancel request" if pairing == "outbound" else "Reject"
        )
        self._actions["unpair"].setVisible(paired)
        switch_values = device.get("features", {}) if paired else {}
        self.feature_settings.setVisible(bool(switch_values))
        show_views = self.feature_tabs.count() > 0 and paired
        self.feature_tabs.setVisible(show_views)
        self._details_column.setAlignment(
            Qt.AlignmentFlag.AlignTop if not show_views else Qt.AlignmentFlag(0)
        )
        if self._feature_dialog is not None:
            self._update_feature_settings(device, switch_values)
        for callback in self._feature_views:
            callback(device if paired else None)

    def _show_feature_settings(self):
        device = self._selected()
        if not device or not device["paired"]:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Device features")
        dialog.setMinimumWidth(400)
        layout = QVBoxLayout(dialog)
        layout.addWidget(_label(device["name"], "section"))
        self._switches = QGridLayout()
        layout.addLayout(self._switches)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        self._feature_dialog = dialog
        self._feature_device = device["device_id"]
        self._update_feature_settings(device, device["features"])
        try:
            dialog.exec()
        finally:
            self._feature_dialog = None
            self._feature_signature = None
            dialog.deleteLater()

    def _update_feature_settings(self, device, values):
        if (
            not device
            or not device["paired"]
            or device["device_id"] != self._feature_device
        ):
            self._feature_dialog.reject()
            return
        signature = tuple((key, value["title"]) for key, value in values.items())
        if signature != self._feature_signature:
            self._feature_signature = signature
            while self._switches.count():
                self._switches.takeAt(0).widget().deleteLater()
            for index, (key, title) in enumerate(signature):
                switch = QCheckBox(title)
                switch.toggled.connect(
                    lambda value, feature=key, device_id=self._feature_device: (
                        self._call("set_feature", device_id, feature, value)
                    )
                )
                row, column = divmod(index, 2)
                self._switches.addWidget(switch, row, column)
        for index, (key, _title) in enumerate(signature):
            switch = self._switches.itemAt(index).widget()
            value = values[key]
            switch.setEnabled(
                self._pending is None and (value["supported"] or value["enabled"])
            )
            switch.blockSignals(True)
            switch.setChecked(value["enabled"])
            switch.blockSignals(False)
            switch.setToolTip(
                "" if value["supported"] else "Unavailable on this device"
            )

    def _show_help(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Android Companion setup")
        dialog.setMinimumWidth(475)
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            _label(
                "1. Open KDE Connect on Android and connect both devices to the "
                "same trusted Wi-Fi or LAN.\n\n"
                "2. Select the private network, start discovery and refresh "
                "both devices if needed.\n\n"
                "3. Request pairing from either device. Compare the verification "
                "code on both screens, then approve on the receiving device. "
                "Reject unexpected requests.\n\n"
                "If the phone does not appear, check that Wi-Fi allows devices to "
                "reach each other and that the firewall allows Duet on the private "
                "network. Duet uses UDP port 1716 and TCP ports 1716–1764."
            )
        )
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()
