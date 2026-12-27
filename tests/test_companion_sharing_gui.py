import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication
from test_companion_sharing import device

from duet.companion import Packet
from duet.companion.sharing import CLIPBOARD, Sharing
from duet.gui.companion_sharing import ClipboardBridge


def test_qt_clipboard_uses_all_enabled_devices_and_blocks_echo():
    app = QApplication.instance() or QApplication([])
    clipboard = app.clipboard()
    sharing = Sharing()
    sent = []

    class Backend:
        def companion_action(self, *args):
            sent.append(args)

    bridge = ClipboardBridge(clipboard, Backend(), sharing)

    def snapshot(device_id, enabled=True):
        return {
            "device_id": device_id,
            "connected": True,
            "paired": True,
            "incoming_capabilities": [CLIPBOARD],
            "features": {"clipboard": {"enabled": enabled}},
        }

    try:
        # Delivery can precede the desktop's first devices snapshot.
        sharing.receive_clipboard(
            None, device(), Packet(CLIPBOARD, {"content": "phone"})
        )
        app.processEvents()
        assert clipboard.text() == "phone"

        bridge.update_devices(
            [snapshot("phone"), snapshot("second"), snapshot("off", False)]
        )
        clipboard.setText("PC")
        assert sent == [
            ("phone", "clipboard", "copy", "PC"),
            ("second", "clipboard", "copy", "PC"),
        ]

        sharing.receive_clipboard(
            None, device(), Packet(CLIPBOARD, {"content": "remote"})
        )
        app.processEvents()
        assert clipboard.text() == "remote"
        assert len(sent) == 2

        sharing.receive_clipboard(
            None, device(), Packet(CLIPBOARD, {"content": "queued"})
        )
        sharing.disable_clipboard(None, "phone")
        app.processEvents()
        assert clipboard.text() == "remote"

        bridge.update_devices([])
        clipboard.setText("local only")
        assert len(sent) == 2
    finally:
        bridge.deleteLater()
        app.processEvents()
        clipboard.clear()
