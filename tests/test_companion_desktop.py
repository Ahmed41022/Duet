from dataclasses import dataclass, replace

import duet.companion_desktop as companion_module
import duet.desktop_runtime as runtime_module
from duet.companion_desktop import CompanionFeature
from duet.core._network import NetworkInterface
from duet.desktop_runtime import DesktopRuntime


@dataclass(frozen=True)
class Phone:
    device_id: str = "test-phone"
    name: str = "Test phone"
    device_type: str = "phone"
    paired: bool = False
    connected: bool = True
    pairing: str | None = None
    verification_code: str | None = None
    incoming_capabilities: tuple[str, ...] = ("test.data",)
    outgoing_capabilities: tuple[str, ...] = ()


class FakeCompanion:
    def __init__(self, state_dir, device_name, *, bind_address, on_device, **options):
        self.bind_address = bind_address
        self.on_device = on_device
        self.calls = []
        self.devices = (Phone(),)

    async def start(self):
        self.calls.append("start")

    async def close(self):
        self.calls.append("close")

    async def discover(self):
        self.calls.append("discover")

    def change_device(self, **changes):
        device = replace(self.devices[0], **changes)
        self.devices = (device,)
        self.on_device(device)

    async def request_pair(self, device_id):
        self.change_device(pairing="outbound", verification_code="853942")

    async def accept_pair(self, device_id):
        self.change_device(paired=True, pairing=None, verification_code=None)

    async def reject_pair(self, device_id):
        self.change_device(pairing=None, verification_code=None)

    async def unpair(self, device_id):
        self.change_device(paired=False)


def test_companion_policy_pairing_and_persistent_feature_switch(tmp_path, monkeypatch):
    public = NetworkInterface("Public", "10.1.1.2", profile="public")
    private = NetworkInterface("Private", "192.168.12.4", profile="private")
    monkeypatch.setattr(
        runtime_module, "list_network_interfaces", lambda: (public, private)
    )
    monkeypatch.setattr(companion_module, "is_address_assigned", lambda _address: True)
    services = []
    disabled = []
    actions = []

    def factory(*args, **kwargs):
        service = FakeCompanion(*args, **kwargs)
        services.append(service)
        return service

    feature = CompanionFeature(
        "test",
        "Test feature",
        outgoing=("test.data",),
        on_disable=lambda controller, device_id: disabled.append(device_id),
        on_action=lambda controller, device, action, data: actions.append(
            (action, data)
        ),
        snapshot=lambda device_id: {"active": True},
    )

    def state(runtime):
        return runtime.snapshot()["companion"]

    device_id = Phone().device_id
    with_runtime = {
        "data_directory": tmp_path,
        "companion_features": (feature,),
        "companion_factory": factory,
    }
    runtime = DesktopRuntime(**with_runtime)
    try:
        assert not state(runtime)["running"]
        assert services == []
        runtime.companion_start(public.address).result(timeout=5)
        assert state(runtime)["error"]
        assert services == []
        runtime.companion_start().result(timeout=5)
        assert state(runtime)["address"] == private.address
        assert not runtime.snapshot()["running"]
        assert [row["name"] for row in state(runtime)["networks"]] == ["Private"]
        runtime.companion_request_pair(device_id).result(timeout=5)
        assert state(runtime)["devices"][0]["verification_code"] == "853942"
        runtime.companion_reject_pair(device_id).result(timeout=5)
        assert not state(runtime)["devices"][0]["pairing"]
        runtime.companion_accept_pair(device_id).result(timeout=5)
        assert not state(runtime)["devices"][0]["features"]["test"]["enabled"]
        runtime.companion_action(device_id, "test", "send", "test data").result(
            timeout=5
        )
        assert not actions
        runtime.companion_set_feature(device_id, "test", True).result(timeout=5)
        runtime.companion_action(device_id, "test", "send", "test data").result(
            timeout=5
        )
        assert actions == [("send", "test data")]
        assert state(runtime)["devices"][0]["features"]["test"]["state"] == {
            "active": True
        }
        runtime.companion_refresh().result(timeout=5)
        assert services[0].calls == ["start", "discover"]
    finally:
        runtime.close()

    assert services[0].calls[-1] == "close"
    assert disabled == [device_id]
    runtime = DesktopRuntime(**with_runtime)
    try:
        runtime.companion_start().result(timeout=5)
        runtime.companion_accept_pair(device_id).result(timeout=5)
        assert state(runtime)["devices"][0]["features"]["test"]["enabled"]
        runtime.companion_unpair(device_id).result(timeout=5)
        runtime.companion_accept_pair(device_id).result(timeout=5)
        assert not state(runtime)["devices"][0]["features"]["test"]["enabled"]

        monkeypatch.setattr(
            companion_module, "is_address_assigned", lambda _address: False
        )
        runtime.companion_refresh().result(timeout=5)
        assert not state(runtime)["running"]
        assert "network changed" in state(runtime)["error"]
        assert services[1].calls[-1] == "close"
    finally:
        runtime.close()
