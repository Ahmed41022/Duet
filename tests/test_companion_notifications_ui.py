import os
from concurrent.futures import Future
from copy import deepcopy

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QSystemTrayIcon, QVBoxLayout, QWidget

from duet.gui.companion import CompanionPanel
from duet.gui.companion_notifications import NotificationPanel, register


class Backend:
    def __init__(self):
        self.actions = []

    def companion_action(self, device, feature, action, data):
        self.actions.append((device, feature, action, data))
        future = Future()
        future.set_result(None)
        return future


class Tray:
    def __init__(self):
        self.messages = []

    def showMessage(self, *args):  # noqa: N802 - Qt method on test double
        self.messages.append(args)


def example():
    return {
        "connected": True,
        "features": {
            "notifications": {
                "enabled": True,
                "supported": True,
                "state": {
                    "reveal": False,
                    "alert": 1,
                    "apps": [{"name": "Generated App", "blocked": False}],
                    "rows": [
                        {
                            "token": 1,
                            "app": "Generated App",
                            "title": "",
                            "text": "",
                            "replyable": False,
                            "clearable": True,
                        }
                    ],
                },
            }
        },
        "device_id": "phone",
        "device_type": "phone",
        "name": "Generated Phone",
        "paired": True,
        "pairing": None,
        "verification_code": None,
    }


def test_notification_pane_private_alerts_and_actions(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QSystemTrayIcon, "supportsMessages", lambda: True)
    backend = Backend()
    window = QWidget()
    window.tray = Tray()
    panel = CompanionPanel(backend, window)
    QVBoxLayout(window).addWidget(panel)
    register(panel, backend)
    view = panel.findChild(NotificationPanel)
    device = example()
    other = deepcopy(device)
    other.update(device_id="other", name="Other test phone")
    other["features"]["notifications"]["state"]["alert"] = 2
    snapshot = {
        "running": True,
        "address": "192.168.0.2",
        "networks": [],
        "devices": [device, other],
    }
    window.resize(920, 620)
    window.show()
    try:
        panel.refresh(snapshot)
        app.processEvents()
        assert view.isVisible()
        state = device["features"]["notifications"]["state"]
        state["apps"].append({"name": "W" * 160, "blocked": False})
        panel.refresh(snapshot)
        app.processEvents()
        assert window.width() == 920
        assert view.apps.minimumSizeHint().width() < 250
        assert view.content.text() == "Contents hidden."
        assert not view.reply.isEnabled()
        assert len(window.tray.messages) == 1
        panel.refresh(snapshot)
        assert len(window.tray.messages) == 1

        view.reveal.click()
        assert backend.actions[-1] == ("phone", "notifications", "reveal", True)
        state = device["features"]["notifications"]["state"]
        state["reveal"] = True
        state["rows"][0].update(
            title="Generated Sender", text="<b>Generated body</b>", replyable=True
        )
        panel.refresh(snapshot)
        assert view.content.text() == "Generated Sender\n<b>Generated body</b>"
        view.reply.setText("Generated reply")
        view.send_reply.click()
        assert backend.actions[-1] == (
            "phone",
            "notifications",
            "reply",
            {"token": 1, "message": "Generated reply"},
        )
        assert view.reply.text() == ""
        panel.refresh(snapshot)
        view.dismiss.click()
        assert backend.actions[-1] == (
            "phone",
            "notifications",
            "dismiss",
            {"token": 1},
        )
        panel.refresh(snapshot)
        view.toggle_filter.click()
        assert backend.actions[-1] == (
            "phone",
            "notifications",
            "block",
            "Generated App",
        )
        state.update(alert=3)
        panel.refresh(snapshot)
        assert len(window.tray.messages) == 2
        all_messages = repr(window.tray.messages)
        for private in (
            "Generated Sender",
            "Generated body",
            "Generated App",
            "Generated Phone",
        ):
            assert private not in all_messages

        view.reveal.click()
        assert view.content.text() == ""
        snapshot["devices"] = [other]
        panel.refresh(snapshot)
        assert view.reply.text() == ""
        assert len(window.tray.messages) == 2
    finally:
        window.close()
