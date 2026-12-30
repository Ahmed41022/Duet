import asyncio
from dataclasses import replace

import pytest

from duet.companion import Device, Packet
from duet.companion.sharing import CLIPBOARD, SHARE_REQUEST, Sharing, features
from duet.companion_desktop import DesktopCompanion
from duet.core._network import NetworkInterface
from duet.core.config import Config
from duet.core.history import HistoryStore, TransferObserver


class SimulatedPhone:
    def __init__(self, tmp_path):
        self.state_dir = tmp_path
        self.received_directory = tmp_path / "Received"
        self.config = Config(received_directory=self.received_directory)
        self.history = HistoryStore(tmp_path / "history.sqlite3")
        self.transfer_observer = TransferObserver(self.history)
        self.payload = []
        self.sent = []
        self.wait = False

    async def receive_payload(self, device_id, packet, sink):
        for block in self.payload:
            await sink(block)
        if self.wait:
            self.wait.set()
            await asyncio.Future()

    async def send(self, device_id, packet):
        self.sent.append((device_id, packet))


def device():
    return Device(
        "phone",
        "Phone",
        "phone",
        True,
        True,
        None,
        None,
        frozenset({CLIPBOARD}),
        frozenset({CLIPBOARD, SHARE_REQUEST}),
    )


def file_packet(name, size):
    return Packet(SHARE_REQUEST, {"filename": name, "open": True}, size, {"port": 1739})


def test_file_and_link_share_use_received_names_and_history(tmp_path):
    async def check():
        peer = SimulatedPhone(tmp_path)
        sharing = Sharing()
        peer.payload = [b"some", b" file"]
        packet = file_packet("../report.txt", 9)
        await sharing.receive_share(peer, device(), packet)
        await sharing.receive_share(peer, device(), packet)
        url = "https://example.com/?query=hello"
        await sharing.receive_share(peer, device(), Packet(SHARE_REQUEST, {"url": url}))
        await peer.transfer_observer.flush()
        files = {
            path.name: path.read_bytes() for path in peer.received_directory.iterdir()
        }
        assert files == {
            "_report.txt": b"some file",
            "_report (1).txt": b"some file",
            "Shared link.txt": url.encode(),
        }
        assert {entry["name"] for entry in peer.history.list()} == files.keys()
        for entry in peer.history.list():
            assert entry["size"] == len(files[entry["name"]])
            assert entry["status"] == "completed"
            assert entry["direction"] == "upload"

    asyncio.run(check())


def test_truncated_and_cancelled_shares_remove_staging_files(tmp_path):
    async def check():
        peer = SimulatedPhone(tmp_path)
        sharing = Sharing()
        peer.payload = [b"short"]
        packet = file_packet("partial.bin", 100)
        with pytest.raises(ValueError, match="declared size"):
            await sharing.receive_share(peer, device(), packet)
        assert not list(peer.received_directory.iterdir())

        peer.wait = asyncio.Event()
        task = asyncio.create_task(sharing.receive_share(peer, device(), packet))
        await asyncio.wait_for(peer.wait.wait(), timeout=3)
        await sharing.cancel_shares(peer, "phone")
        await task
        await peer.transfer_observer.flush()
        assert not list(peer.received_directory.iterdir())
        assert {item["status"] for item in peer.history.list()} == {"cancelled"}

    asyncio.run(check())


def test_large_file_crosses_stage_chunk_boundary(tmp_path):
    async def check():
        peer = SimulatedPhone(tmp_path)
        sharing = Sharing()
        fragment = b"a" * (5 * 1024 * 1024)
        peer.payload = [fragment, fragment, b"tail"]
        packet = file_packet("large.bin", 2 * len(fragment) + 4)
        await sharing.receive_share(peer, device(), packet)
        assert (peer.received_directory / "large.bin").read_bytes() == (
            fragment + fragment + b"tail"
        )
        await peer.transfer_observer.flush()

    asyncio.run(check())


def test_clipboard_ignores_unpaired_devices_and_invalidates_queued_text(tmp_path):
    async def check():
        peer = SimulatedPhone(tmp_path)
        clipboard, _ = features()
        sharing = clipboard.adapter
        updates = []
        sharing.deliver_clipboard = lambda *event: updates.append(event)
        packet = Packet(CLIPBOARD, {"content": "phone secret"})
        unpaired = replace(device(), paired=False)
        sharing.receive_clipboard(peer, unpaired, packet)
        await sharing.clipboard_action(peer, unpaired, "copy", "PC secret")
        assert updates == peer.sent == []

        sharing.receive_clipboard(peer, device(), packet)
        device_id, text, session = updates[0]
        received = []
        sharing.apply_clipboard(device_id, session, lambda: received.append(text))
        assert received == ["phone secret"]
        clipboard.on_disable(peer, device_id)
        sharing.apply_clipboard(device_id, session, lambda: received.append(text))
        assert received == ["phone secret"]

        await sharing.clipboard_action(peer, device(), "copy", "PC secret")
        assert peer.sent == [("phone", Packet(CLIPBOARD, {"content": "PC secret"}))]
        assert not list(tmp_path.iterdir())

    asyncio.run(check())


def test_preferences_gate_packet_dispatch_per_device(tmp_path):
    async def check():
        first = device()
        second = replace(first, device_id="second")
        peer = SimulatedPhone(tmp_path)
        config = peer.config
        feature_list = features()
        received = []
        feature_list[0].adapter.deliver_clipboard = lambda device_id, text, _: (
            received.append((device_id, text))
        )

        class Service:
            devices = [first, second]

            def __init__(self, *args, on_packet, **kwargs):
                self.on_packet = on_packet

            async def start(self):
                pass

            async def close(self):
                pass

        instance = None

        def factory(*args, **kwargs):
            nonlocal instance
            instance = Service(*args, **kwargs)
            return instance

        controller = DesktopCompanion(
            tmp_path, config, feature_list, peer.transfer_observer, factory=factory
        )
        address = "192.168.1.2"
        await controller.start(address, [NetworkInterface("Test", address)])
        try:
            packet = Packet(CLIPBOARD, {"content": "clipboard secret"})
            await instance.on_packet(first, packet)
            assert not received
            await controller.set_feature(first.device_id, "clipboard", True)
            await instance.on_packet(second, packet)
            assert not received
            await instance.on_packet(first, packet)
            assert received == [(first.device_id, "clipboard secret")]
            stored = (tmp_path / "desktop-features.json").read_text(encoding="utf-8")
            assert "clipboard secret" not in stored
            await controller.set_feature(first.device_id, "clipboard", False)
            await instance.on_packet(first, packet)
            assert len(received) == 1
        finally:
            await controller.stop()

    asyncio.run(check())
