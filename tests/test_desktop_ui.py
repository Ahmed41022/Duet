import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QCoreApplication, QEvent, QTimer  # noqa: E402
from PySide6.QtGui import QDesktopServices  # noqa: E402
from PySide6.QtWidgets import (
    QApplication,  # noqa: E402
    QCheckBox,  # noqa: E402
    QLabel,  # noqa: E402
    QPushButton,  # noqa: E402
    QSystemTrayIcon,  # noqa: E402
)

from duet.gui.window import (  # noqa: E402
    MainWindow,
    SettingsDialog,
    TrustDialog,
    _pairing_qr_payload,
)


class FakeBackend:
    def __init__(self):
        self.calls = []
        self.received = []
        self.data = {
            "running": False,
            "url": None,
            "pin": None,
            "token": None,
            "devices": [],
            "transfers": [],
            "history": [],
            "outbox": [],
            "messages": [],
            "received_directory": "C:/Duet/Received",
            "idle_timeout_seconds": 900,
            "bind": None,
            "error": None,
            "network_name": None,
            "network_is_public": False,
        }

    def snapshot(self):
        return self.data

    def start(self):
        self.calls.append(("start",))
        self.data.update(
            running=True,
            url="http://192.168.1.4:8765/",
            pin="123456",
            token="secret-token",
        )

    def stop(self):
        self.calls.append(("stop",))
        self.data.update(running=False, url=None, pin=None, token=None)

    def close(self):
        self.calls.append(("close",))

    def revoke(self, device_id):
        self.calls.append(("revoke", device_id))

    def offer(self, path):
        self.calls.append(("offer", path))

    def remove_offer(self, offer_id):
        self.calls.append(("remove_offer", offer_id))
        self.data["outbox"] = [
            offer for offer in self.data["outbox"] if offer["id"] != offer_id
        ]

    def send_text(self, text):
        self.calls.append(("send_text", text))

    def search_history(self, query):
        self.calls.append(("search_history", query))

    def take_received(self):
        received, self.received = self.received, []
        return received

    def configure(
        self, received_directory, idle_timeout_seconds, bind=None, *, https=False
    ):
        self.calls.append(
            ("configure", received_directory, idle_timeout_seconds, bind, https)
        )
        self.data.update(
            received_directory=received_directory,
            idle_timeout_seconds=idle_timeout_seconds,
            bind=bind,
            https=https,
        )


@pytest.fixture(scope="module")
def app():
    existing = QApplication.instance()
    instance = existing or QApplication([])
    yield instance
    if existing is None:
        instance.shutdown()


@pytest.fixture
def window(app):
    backend = FakeBackend()
    widget = MainWindow(backend, poll_interval_ms=60_000)
    yield widget, backend
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_start_stop_qr_and_plain_address(window):
    widget, backend = window
    widget.toggle_server()
    assert backend.calls[0] == ("start",)
    assert widget.address_label.text() == "http://192.168.1.4:8765/"
    assert widget.pin_label.text() == "PIN  123456"
    assert not widget.qr_label.pixmap().isNull()
    assert "secret-token" not in widget.address_label.text()
    widget.toggle_server()
    assert backend.calls[1] == ("stop",)
    assert widget.address_label.text() == "Not running"


def test_qr_encodes_token_only_in_fragment():
    target = _pairing_qr_payload("http://192.168.1.4:8765/?lang=en", "sensitive value")
    assert target == "http://192.168.1.4:8765/?lang=en#token=sensitive+value"


def test_active_https_qr_and_trust_dialog(window, app, monkeypatch):
    widget, backend = window
    url = "https://192.168.123.254:43434"
    fingerprint = ":".join(["AB"] * 32)
    path = "C:/Duet/local data/tls/duet-root.cer"
    token = "a" * 43
    backend.data.update(
        running=True,
        url=url,
        pin="123456",
        token=token,
        tls_fingerprint=fingerprint,
        tls_certificate_path=path,
    )
    widget.show()
    widget.resize(960, 680)
    widget.refresh()
    app.processEvents()
    assert widget.size().width() == 960
    assert widget.size().height() == 680
    assert widget.trust_button.isVisible()
    assert widget.address_label.text() == url
    assert widget._qr_target == f"{url}#token={token}&fingerprint=" + "ab" * 32
    qr = widget.qr_label.pixmap().toImage()
    assert 160 <= qr.width() <= 190
    assert qr.pixelColor(0, 0).name() == "#ffffff"
    assert all(qr.pixelColor(x, 0).name() == "#ffffff" for x in range(qr.width()))

    def verify(dialog):
        assert dialog.certificate_path.text() == path
        assert dialog.certificate_path.isReadOnly()
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        buttons["Copy fingerprint"].click()
        assert app.clipboard().text() == fingerprint
        buttons["Copy path"].click()
        assert app.clipboard().text() == path
        return dialog.DialogCode.Accepted

    monkeypatch.setattr(TrustDialog, "exec", verify)
    widget.trust_button.click()
    widget.toggle_server()
    assert widget.trust_button.isHidden()


def test_snapshot_records_render_and_device_revocation(window):
    widget, backend = window
    backend.data.update(
        running=True,
        url="http://192.168.1.4:8765/",
        pin="654321",
        token="token",
        devices=[{"id": "dev-1", "name": "Pixel", "connected_at": "Just now"}],
        transfers=[
            {
                "id": "t1",
                "name": "photo.jpg",
                "direction": "upload",
                "progress": 0.5,
                "bytes_done": 512,
                "bytes_total": 1024,
                "status": "Receiving",
            }
        ],
        history=[
            {
                "id": "h1",
                "name": "notes.txt",
                "direction": "download",
                "status": "Complete",
                "completed_at": "10:40",
                "size": 12,
            }
        ],
        outbox=[{"id": "o1", "name": "archive.zip", "size": 2048}],
        messages=[
            {
                "id": "m1",
                "direction": "incoming",
                "text": "hello",
                "created_at": "10:42",
            }
        ],
    )
    widget.refresh()
    assert widget.devices_table.rowCount() == 1
    assert widget.transfers_table.rowCount() == 1
    assert widget.outbox_table.rowCount() == 1
    assert widget.history_table.rowCount() == 1
    assert widget.messages_list.count() == 1
    assert "hello" in widget.messages_list.item(0).text()
    widget._revoke("dev-1")
    assert ("revoke", "dev-1") in backend.calls
    widget.outbox_table.cellWidget(0, 2).click()
    assert ("remove_offer", "o1") in backend.calls
    assert widget.outbox_table.rowCount() == 0


def test_send_text_and_offers_delegate_to_backend(window):
    widget, backend = window
    widget.toggle_server()
    widget.message_edit.setPlainText("hello https://example.test")
    widget.send_text()
    widget._offer("C:/generated/photo.bin")
    assert ("send_text", "hello https://example.test") in backend.calls
    assert ("offer", "C:/generated/photo.bin") in backend.calls
    assert widget.message_edit.toPlainText() == ""


def test_history_search_ignores_stale_results_and_renders_matches(window):
    widget, backend = window
    widget.history_search.setText("  notes  ")
    widget._search_timer.timeout.emit()
    assert ("search_history", "notes") in backend.calls
    backend.data.update(history_query="old", history=[{"name": "old.txt"}])
    widget.refresh()
    assert widget.history_table.rowCount() == 0
    assert widget.history_summary.text() == "Searching…"
    backend.data.update(history_query="notes", history=[{"name": "notes.txt"}])
    widget.refresh()
    assert "notes.txt" in widget.history_table.item(0, 0).text()
    widget.history_search.clear()
    widget._search_timer.timeout.emit()
    assert ("search_history", "") in backend.calls


def test_tray_notifies_once_and_discards_events_when_unavailable(window, monkeypatch):
    widget, backend = window
    tray = QSystemTrayIcon(widget)
    messages = []
    monkeypatch.setattr(tray, "showMessage", lambda *args: messages.append(args))
    monkeypatch.setattr(QSystemTrayIcon, "supportsMessages", lambda: True)
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", lambda: False)
    widget.tray = tray
    backend.received = ["missed.txt"]
    widget._notify_received()
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", lambda: True)
    backend.received = ["notes.txt"]
    widget._notify_received()
    widget._notify_received()
    backend.received = ["photo.jpg", "slides.pdf"]
    widget._notify_received()
    assert messages == [
        ("Duet · Received", "notes.txt"),
        ("Duet · Received", "2 files received"),
    ]


def test_settings_apply_to_runtime(window, monkeypatch):
    widget, backend = window
    backend.data["network_addresses"] = [
        {"address": "192.168.1.4", "name": "Home Wi-Fi"},
        "192.168.137.1",
    ]

    def accept(dialog):
        assert isinstance(dialog, SettingsDialog)
        dialog.directory.setText("C:/Duet/Incoming")
        dialog.timeout.setValue(1200)
        dialog.bind.setCurrentIndex(dialog.bind.findData("192.168.137.1"))
        assert not dialog.https.isChecked()
        dialog.https.setChecked(True)
        return dialog.DialogCode.Accepted

    monkeypatch.setattr(SettingsDialog, "exec", accept)
    widget.open_settings()
    assert (
        "configure",
        "C:/Duet/Incoming",
        1200,
        "192.168.137.1",
        True,
    ) in backend.calls
    assert SettingsDialog(backend.snapshot(), widget).https.isChecked()


def test_open_received_creates_directory_on_click(window, tmp_path, monkeypatch):
    widget, backend = window
    folder = tmp_path / "new" / "Received"
    backend.data["received_directory"] = str(folder)
    opened = []

    def open_url(url):
        assert folder.is_dir()
        opened.append(url.toLocalFile())
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", open_url)
    widget.refresh()
    assert not folder.exists()
    widget.open_received()
    assert opened == [folder.as_posix()]


def test_open_received_reports_failures(window, tmp_path, monkeypatch):
    widget, backend = window
    file = tmp_path / "file"
    file.touch()
    backend.data["received_directory"] = str(file)
    monkeypatch.setattr(
        QDesktopServices, "openUrl", lambda _: pytest.fail("Opened file")
    )
    widget.refresh()
    widget.open_received()
    assert "Could not create the Received folder" in widget.status_label.text()

    backend.data["received_directory"] = str(tmp_path / "Received")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _: False)
    widget.refresh()
    widget.open_received()
    assert "Could not open the Received folder" in widget.status_label.text()


@pytest.mark.parametrize("action", ["close", "quit"])
def test_desktop_process_exits_cleanly(action):
    import subprocess
    import sys

    # A native teardown fault happens after pytest assertions, at process exit.
    driver = """
import sys
from unittest.mock import patch
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from duet.gui.__main__ import MainWindow, main

show = MainWindow.show
workers = []
def show_then_exit(window):
    show(window)
    workers.append(window.backend._thread)
    close = window.close if sys.argv[1] == "close" else QApplication.instance().quit
    QTimer.singleShot(0, close)

with patch.object(MainWindow, "show", show_then_exit):
    assert main() == 0
assert len(workers) == 1 and not workers[0].is_alive()
"""
    subprocess.run([sys.executable, "-c", driver, action], check=True, timeout=30)


def test_companion_panel_usable_at_minimum_size(app):
    backend = FakeBackend()
    backend.companion_feature = lambda key: None
    backend.companion_start = lambda address: backend.calls.append(
        ("discovery", address)
    )
    backend.companion_accept_pair = lambda device_id: backend.calls.append(
        ("approve", device_id)
    )
    phone = {
        "name": "Test phone",
        "device_id": "phone",
        "connected": True,
        "paired": False,
        "pairing": "inbound",
        "verification_code": "651282",
    }
    companion = {
        "running": True,
        "address": "192.168.4.2",
        "devices": [phone],
        "networks": [{"name": "Wi-Fi", "address": "192.168.4.2"}],
    }
    backend.data["companion"] = companion
    window = MainWindow(backend, poll_interval_ms=60_000)
    try:
        window.resize(960, 680)
        panel = window.companion_panel
        observed = []
        selected = []
        panel.add_observer(observed.append)
        for index in range(5):
            feature_panel = QLabel(f"Feature panel {index}")
            feature_panel.setMinimumHeight(230)
            panel.add_feature_panel(
                f"Panel {index}", feature_panel, on_device=selected.append
            )
        window.mode_tabs.setCurrentWidget(panel)
        window.show()
        window.refresh()
        app.processEvents()
        assert window.width() == 960 and window.height() == 680
        assert "“Test phone”" in panel.code.text()
        assert "651282" in panel.code.text()
        panel._actions["accept_pair"].click()
        assert backend.calls[-1] == ("approve", "phone")
        assert not backend.data["running"]

        phone.update(
            paired=True,
            pairing=None,
            verification_code=None,
            features={
                f"feature-{index}": {
                    "title": f"Usable feature {index}",
                    "supported": True,
                    "enabled": False,
                    "state": None,
                }
                for index in range(9)
            },
        )
        window.refresh()
        app.processEvents()
        assert panel.feature_tabs.isVisible()
        assert panel.feature_tabs.currentWidget().height() >= 230
        assert selected[-1]["device_id"] == "phone"
        assert len(observed[-1][0]["features"]) == 9
        dialog_contents = []

        def close_features():
            dialog = app.activeModalWidget()
            dialog_contents.extend(dialog.findChildren(QCheckBox))
            dialog.close()

        QTimer.singleShot(0, close_features)
        panel.feature_settings.click()
        assert len(dialog_contents) == 9
        companion.update(running=False, devices=[], address=None)
        window.refresh()
        assert observed[-1] == []
        assert selected[-1] is None
    finally:
        window.close()
