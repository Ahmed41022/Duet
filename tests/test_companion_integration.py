"""Run the real desktop worker and an encrypted peer on isolated loopback sockets."""

import asyncio
import socket

from duet import companion_desktop, desktop_runtime
from duet.companion import Companion, Packet
from duet.core._network import NetworkInterface
from duet.core.config import Config
from duet.desktop_runtime import DesktopRuntime


async def eventually(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.03)


def test_desktop_pair_enable_receive_and_revoke(tmp_path, monkeypatch):
    network = NetworkInterface("Test Wi-Fi", "192.168.80.12", "wifi", "private")
    monkeypatch.setattr(desktop_runtime, "list_network_interfaces", lambda: (network,))
    monkeypatch.setattr(companion_desktop, "is_address_assigned", lambda _: True)
    received = tmp_path / "Received"

    async def exercise():
        loopback = "127.0.0.1"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind((loopback, 0))
            phone_port = probe.getsockname()[1]

        def local_service(*args, **kwargs):
            assert kwargs["bind_address"] == network.address
            kwargs.update(
                bind_address=loopback,
                discovery_port=0,
                tcp_port=0,
                discovery_targets=[(loopback, phone_port)],
            )
            return Companion(*args, **kwargs)

        share = "kdeconnect.share.request"
        phone = Companion(
            tmp_path / "phone",
            "Test phone",
            bind_address=loopback,
            discovery_port=phone_port,
            tcp_port=0,
            discovery_targets=[],
            outgoing_capabilities=[share],
        )
        desktop = DesktopRuntime(
            data_directory=tmp_path / "desktop",
            config=Config(received_directory=received),
            companion_factory=local_service,
        )

        def devices():
            return desktop.snapshot()["companion"]["devices"]

        async def run_command(future):
            await asyncio.wrap_future(future)
            assert not desktop.snapshot()["companion"]["error"]

        try:
            assert not desktop.snapshot()["companion"]["running"]
            await phone.start()
            await run_command(desktop.companion_start())
            await eventually(lambda: phone.devices and devices())
            target = phone.devices[0].device_id
            await phone.request_pair(target)
            await eventually(lambda: devices()[0]["pairing"] == "inbound")
            assert (
                devices()[0]["verification_code"] == phone.devices[0].verification_code
            )
            await run_command(desktop.companion_accept_pair(phone.device_id))
            await eventually(lambda: phone.devices[0].paired and devices()[0]["paired"])
            assert not devices()[0]["features"]["share"]["enabled"]
            await run_command(
                desktop.companion_set_feature(phone.device_id, "share", True)
            )
            link = "https://example.invalid/generated"
            await phone.send(target, Packet(share, {"url": link}))
            await eventually(lambda: desktop.snapshot()["history"])
            rows = desktop.snapshot()["history"]
            assert len(rows) == 1 and rows[0]["status"] == "completed"
            assert (received / rows[0]["name"]).read_text(encoding="utf-8") == link
            assert not desktop.snapshot()["running"]
            await run_command(desktop.companion_unpair(phone.device_id))
            await eventually(lambda: not phone.devices[0].paired)
            assert not devices()[0]["features"]
            await run_command(desktop.companion_stop())
            assert not devices()
        finally:
            await phone.close()
            await asyncio.to_thread(desktop.close)

    asyncio.run(exercise())
