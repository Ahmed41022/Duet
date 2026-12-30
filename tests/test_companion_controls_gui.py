import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QWidget

from duet.companion.controls import FIND, MPRIS_REQUEST
from duet.gui.companion_controls import ControlsPanel, DeviceAlerts


def test_controls_fit_small_view_and_find_can_be_dismissed(monkeypatch):
    app = QApplication.instance() or QApplication([])
    actions = []
    beeps = []
    monkeypatch.setattr(QApplication, "beep", lambda: beeps.append(True))

    class Backend:
        def companion_action(self, *args):
            actions.append(args)

    backend = Backend()
    view = ControlsPanel(backend)
    parent = QWidget()
    alerts = DeviceAlerts(parent, backend)
    device = {
        "device_id": "phone",
        "name": "Test phone",
        "connected": True,
        "paired": True,
        "incoming_capabilities": [FIND, MPRIS_REQUEST],
        "features": {
            "status": {"enabled": True, "state": {"level": 42, "charging": True}},
            "find": {"enabled": True, "state": {"request_id": 1}},
            "media": {
                "enabled": True,
                "state": {"players": [{"name": "Music", "canGoNext": False}]},
            },
        },
    }
    try:
        view.resize(500, 280)
        view.show()
        app.processEvents()
        view.set_device(device)
        assert view.size().width() == 500
        assert view.size().height() == 280
        assert view.battery.text() == "Battery 42% | Charging"
        assert view.ring.isEnabled()
        assert not view.playback["Next"].isEnabled()
        view.ring.click()
        view.playback["Play"].click()
        assert actions == [
            ("phone", "find", "ring", None),
            ("phone", "media", "Play", "Music"),
        ]

        alerts.update([device])
        assert alerts.dialog.isVisible() and alerts.timer.isActive()
        assert beeps == [True]
        alerts.dialog.reject()
        alerts.update([device])
        assert not alerts.dialog.isVisible() and not alerts.timer.isActive()
        assert actions[-1] == ("phone", "find", "dismiss", 1)

        view.set_device(None)
        assert not view.ring.isEnabled()
        assert not view.playback["Play"].isEnabled()
    finally:
        alerts.timer.stop()
        alerts.dialog.hide()
        view.close()
        parent.close()
