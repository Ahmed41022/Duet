"""Qt clipboard bridge for the companion's worker-thread handlers."""

from __future__ import annotations

from threading import Lock
from typing import TYPE_CHECKING
from uuid import uuid4

from PySide6.QtCore import QMimeData, QObject, Qt, Signal, Slot
from PySide6.QtGui import QClipboard, QGuiApplication
from PySide6.QtWidgets import QLabel

from duet.companion.sharing import CLIPBOARD, Sharing

if TYPE_CHECKING:
    from duet.desktop_runtime import DesktopRuntime
    from duet.gui.companion import CompanionPanel

_ORIGIN = "application/x-duet-companion-clipboard"


def _enabled(device: dict) -> bool:
    return bool(
        device.get("paired")
        and device.get("connected")
        and device.get("features", {}).get("clipboard", {}).get("enabled")
    )


class ClipboardBridge(QObject):
    """Access system clipboard data on Qt's GUI thread."""

    _remote_ready = Signal()

    def __init__(
        self,
        clipboard: QClipboard,
        backend: DesktopRuntime,
        sharing: Sharing,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._clipboard = clipboard
        self._backend = backend
        self._sharing = sharing
        self._devices: dict[str, dict] = {}
        self._origin = uuid4().hex.encode("ascii")
        self._pending_lock = Lock()
        self._pending: tuple[str, str, object] | None = None
        self._remote_ready.connect(
            self._apply_remote, Qt.ConnectionType.QueuedConnection
        )
        clipboard.dataChanged.connect(self._send_local)
        sharing.deliver_clipboard = self._queue_remote

    def update_devices(self, devices: list[dict]) -> None:
        self._devices = {
            device["device_id"]: device for device in devices if _enabled(device)
        }

    def _queue_remote(self, device_id: str, text: str, session: object) -> None:
        with self._pending_lock:
            was_empty = self._pending is None
            self._pending = (device_id, text, session)
        if was_empty:
            self._remote_ready.emit()

    @Slot()
    def _apply_remote(self) -> None:
        with self._pending_lock:
            pending, self._pending = self._pending, None
        if pending is None:
            return
        device_id, text, session = pending

        def apply() -> None:
            mime = QMimeData()
            mime.setText(text)
            mime.setData(_ORIGIN, self._origin)
            self._clipboard.setMimeData(mime, QClipboard.Mode.Clipboard)

        self._sharing.apply_clipboard(device_id, session, apply)

    @Slot()
    def _send_local(self) -> None:
        if not self._devices:
            return
        mime = self._clipboard.mimeData(QClipboard.Mode.Clipboard)
        if (
            mime is None
            or not mime.hasFormat("text/plain")
            or bytes(mime.data(_ORIGIN)) == self._origin
        ):
            return
        text = mime.text()
        for device_id, device in self._devices.items():
            if CLIPBOARD in device.get("incoming_capabilities", ()):
                self._backend.companion_action(device_id, "clipboard", "copy", text)


def register(panel: CompanionPanel, backend: DesktopRuntime) -> None:
    """Install the system clipboard hook alongside per-device feature settings."""
    feature = backend.companion_feature("clipboard")
    if feature is None or not isinstance(feature.adapter, Sharing):
        return
    bridge = ClipboardBridge(
        QGuiApplication.clipboard(), backend, feature.adapter, panel
    )
    panel.add_observer(bridge.update_devices)
    label = QLabel(
        "Clipboard sync sends new copies of plain text to each enabled device. "
        "On Android 10 and later, use your companion app's Send Clipboard action. "
        "Shared files, links and text appear in Received."
    )
    label.setWordWrap(True)
    panel.add_feature_panel("Sharing", label, on_device=lambda _: None)
