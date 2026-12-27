"""Qt Android notification view and private system tray alerts."""

from PySide6.QtCore import Qt, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

_KEY = "notifications"
_ALERT_TITLE = "Duet · Android notification"
_ALERT_MESSAGE = "Open Duet to view your phone notifications."


def _plain(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def _feature(device):
    return device.get("features", {}).get(_KEY, {}) if device else {}


class NotificationPanel(QWidget):
    """Show selected phone state and issue confirmed user actions."""

    def __init__(self, backend, parent=None):
        super().__init__(parent)
        self._backend = backend
        self._device_id = None
        self._online = False
        self._rows = []
        self._apps = []
        self._alerts = {}
        self._pending = None
        self._conceal_pending = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        self.status = _plain("Select a paired Android phone.")
        outer.addWidget(self.status)
        self.controls = QWidget()
        outer.addWidget(self.controls, 1)
        controls = QVBoxLayout(self.controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(4)

        filters = QHBoxLayout()
        controls.addLayout(filters)
        self.reveal = QCheckBox("Show contents")
        self.reveal.toggled.connect(self._reveal_changed)
        filters.addWidget(self.reveal)
        self.apps = QComboBox()
        self.apps.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.apps.setMinimumContentsLength(10)
        self.apps.setAccessibleName("Filter notifications by app")
        self.apps.currentIndexChanged.connect(self._render_filter)
        filters.addWidget(self.apps, 1)
        self.toggle_filter = QPushButton("Block app")
        self.toggle_filter.clicked.connect(self._filter_app)
        filters.addWidget(self.toggle_filter)

        body = QHBoxLayout()
        controls.addLayout(body, 1)
        self.notifications = QListWidget()
        self.notifications.setAccessibleName("Phone notifications")
        self.notifications.currentRowChanged.connect(self._change_row)
        body.addWidget(self.notifications, 1)
        details = QVBoxLayout()
        body.addLayout(details, 1)
        self.content = _plain()
        self.content.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.content)
        details.addWidget(scroll, 1)
        self.dismiss = QPushButton("Dismiss on phone")
        self.dismiss.clicked.connect(self._dismiss)
        details.addWidget(self.dismiss)
        reply_row = QHBoxLayout()
        details.addLayout(reply_row)
        self.reply = QLineEdit()
        self.reply.setPlaceholderText("Write a reply")
        self.reply.setAccessibleName("Notification reply")
        self.reply.setMaxLength(4000)
        self.reply.textChanged.connect(self._update_reply)
        reply_row.addWidget(self.reply, 1)
        self.send_reply = QPushButton("Send")
        self.send_reply.setAccessibleName("Send notification reply")
        self.send_reply.clicked.connect(self._send_reply)
        reply_row.addWidget(self.send_reply)
        self.controls.hide()

    def update_device(self, device):
        if self._pending is not None and self._pending.done():
            self._pending = None
            self._conceal_pending = False
        feature = _feature(device)
        enabled = feature.get("enabled", False)
        identity = device["device_id"] if device else None
        if identity != self._device_id:
            self.reply.clear()
        self._device_id = identity
        self._online = bool(enabled and device.get("connected"))
        self.controls.setVisible(enabled)
        if device is None:
            status = "Select a paired Android phone."
        elif not feature.get("supported"):
            status = "Notification sync is unavailable on this phone."
        elif not enabled:
            status = "Enable Notifications in Manage device features."
        elif not self._online:
            status = "Phone offline. Notifications resume when it reconnects."
        else:
            status = ""
        state = feature.get("state") or {}
        if enabled and self._online and not state.get("rows"):
            status = "No phone notifications."
        self.status.setText(status)
        self.status.setVisible(bool(status))
        self.reveal.blockSignals(True)
        reveal = bool(state.get("reveal")) and not self._conceal_pending
        self.reveal.setChecked(reveal)
        self.reveal.blockSignals(False)
        if not self.reveal.isChecked() or not self._online:
            self.reply.clear()
        self.reveal.setEnabled(self._can_act())
        self._update_apps(state.get("apps", []))
        rows = state.get("rows", [])
        if not reveal:
            rows = [dict(row, title="", text="", replyable=False) for row in rows]
        self._update_rows(rows)

    def observe_devices(self, devices):
        active_alerts = {}
        for device in devices:
            feature = _feature(device)
            if feature.get("enabled"):
                state = feature.get("state") or {}
                alert = state.get("alert", 0)
                if alert:
                    active_alerts[device["device_id"]] = alert
        updated = any(
            alert != self._alerts.get(device_id)
            for device_id, alert in active_alerts.items()
        )
        self._alerts = active_alerts
        if updated:
            tray = getattr(self.window(), "tray", None)
            if tray and QSystemTrayIcon.supportsMessages():
                tray.showMessage(_ALERT_TITLE, _ALERT_MESSAGE)

    def _can_act(self):
        return self._online and self._pending is None

    def _action(self, action, data):
        if not self._can_act():
            return
        try:
            self._pending = self._backend.companion_action(
                self._device_id, _KEY, action, data
            )
        except (OSError, RuntimeError, ValueError):
            self.status.setText("The notification action could not be sent.")
            self.status.show()
        self.reveal.setEnabled(self._can_act())
        self._render_filter()
        self._render_row()

    def _update_apps(self, apps):
        if apps != self._apps:
            prior = self.apps.currentData()
            self._apps = apps
            self.apps.blockSignals(True)
            self.apps.clear()
            for app in apps:
                name = app["name"]
                self.apps.addItem(f"{name} (blocked)" if app["blocked"] else name, name)
            self.apps.setCurrentIndex(max(0, self.apps.findData(prior)))
            self.apps.blockSignals(False)
        self._render_filter()

    @Slot()
    def _render_filter(self):
        row = self.apps.currentIndex()
        self.apps.setEnabled(bool(self._apps))
        self.toggle_filter.setEnabled(row >= 0 and self._can_act())
        blocked = row >= 0 and self._apps[row]["blocked"]
        self.toggle_filter.setText("Allow app" if blocked else "Block app")

    def _filter_app(self):
        row = self.apps.currentIndex()
        if row >= 0:
            entry = self._apps[row]
            self._action("unblock" if entry["blocked"] else "block", entry["name"])

    def _reveal_changed(self, checked):
        if not checked:
            self.reply.clear()
            self.content.setText("")
            self.notifications.clear()
            self._rows = []
        self._action("reveal", checked)
        self._conceal_pending = not checked and self._pending is not None

    def _update_rows(self, rows):
        if rows != self._rows:
            old = self._selected_row()
            identity = old["token"] if old else None
            self._rows = rows
            self.notifications.blockSignals(True)
            self.notifications.clear()
            selected = 0 if rows else -1
            for index, row in enumerate(rows):
                label = f"{row['app']} · {row['title']}" if row["title"] else row["app"]
                self.notifications.addItem(QListWidgetItem(label))
                if row["token"] == identity:
                    selected = index
            self.notifications.setCurrentRow(selected)
            self.notifications.blockSignals(False)
            current = self._selected_row()
            if current is None or current["token"] != identity:
                self.reply.clear()
        self._render_row()

    def _selected_row(self):
        index = self.notifications.currentRow()
        return self._rows[index] if 0 <= index < len(self._rows) else None

    @Slot()
    def _change_row(self):
        self.reply.clear()
        self._render_row()

    def _render_row(self):
        row = self._selected_row()
        text = ""
        if row:
            text = (
                "\n".join(part for part in (row["title"], row["text"]) if part)
                if self.reveal.isChecked()
                else "Contents hidden."
            )
        self.content.setText(text)
        self.dismiss.setEnabled(bool(row and row["clearable"] and self._can_act()))
        self.reply.setEnabled(
            bool(
                row and row["replyable"] and self._can_act() and self.reveal.isChecked()
            )
        )
        self._update_reply()

    @Slot()
    def _update_reply(self):
        self.send_reply.setEnabled(
            self.reply.isEnabled() and bool(self.reply.text().strip())
        )

    def _dismiss(self):
        row = self._selected_row()
        if row and row["clearable"]:
            self._action("dismiss", {"token": row["token"]})

    def _send_reply(self):
        row = self._selected_row()
        message = self.reply.text().strip()
        if row and row["replyable"] and self.reply.isEnabled() and message:
            self.reply.clear()
            self._action("reply", {"token": row["token"], "message": message})

    def hideEvent(self, event):  # noqa: N802 - Qt virtual method
        self.reply.clear()
        super().hideEvent(event)


def register(panel, backend):
    view = NotificationPanel(backend, panel)
    panel.add_feature_panel("Notifications", view, on_device=view.update_device)
    panel.add_observer(view.observe_devices)
