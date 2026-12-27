"""Desktop policy and feature dispatch for the Android companion."""

import asyncio
import inspect
import json
import socket
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from duet.core._network import is_address_assigned, is_private_ipv4, select_network


@dataclass(frozen=True)
class CompanionFeature:
    key: str
    title: str
    incoming: tuple[str, ...] = ()
    outgoing: tuple[str, ...] = ()
    on_packet: Callable | None = None
    on_device: Callable | None = None
    on_disable: Callable | None = None
    on_action: Callable | None = None
    snapshot: Callable | None = None
    adapter: object | None = None


async def _call(callback, *args):
    if callback is not None:
        result = callback(*args)
        if inspect.isawaitable(result):
            return await result
    return None


def eligible_networks(networks):
    return tuple(
        network
        for network in networks
        if is_private_ipv4(network.address) and network.profile != "public"
    )


class DesktopCompanion:
    """Own the opt-in service and enabled features on the desktop worker."""

    def __init__(self, state_dir, config, features, transfer_observer, factory=None):
        self.state_dir = Path(state_dir)
        self.config = config
        self.transfer_observer = transfer_observer
        self._features = {feature.key: feature for feature in features}
        if len(self._features) != len(features):
            raise ValueError("Duplicate companion feature")
        self._factory = factory
        self._service = None
        self._network = None
        self._preferences = {}
        self._events = {}
        self._devices = {}
        self._notification_lock = asyncio.Lock()
        self.error = None

    def feature(self, key):
        return self._features.get(key)

    @property
    def received_directory(self):
        return self.config.received_directory

    @property
    def address(self):
        return self._network.address if self._network else None

    def _read_preferences(self):
        try:
            values = json.loads(
                (self.state_dir / "desktop-features.json").read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            return {}
        if not isinstance(values, dict) or any(
            not isinstance(keys, list) or not all(isinstance(key, str) for key in keys)
            for keys in values.values()
        ):
            raise ValueError("Could not read companion feature settings")
        return values

    def _save_preferences(self, values):
        self.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        with NamedTemporaryFile(dir=self.state_dir, delete=False) as temporary:
            path = Path(temporary.name)
        try:
            path.write_text(json.dumps(values, indent=2) + "\n", encoding="utf-8")
            path.replace(self.state_dir / "desktop-features.json")
        finally:
            path.unlink(missing_ok=True)

    async def start(self, bind, networks):
        if self._service is not None:
            return
        network = select_network(bind, candidates=eligible_networks(networks))
        factory = self._factory
        if factory is None:
            from duet.companion import Companion

            factory = Companion
        self._preferences = await asyncio.to_thread(self._read_preferences)
        service = factory(
            self.state_dir,
            socket.gethostname() or "Duet PC",
            bind_address=network.address,
            incoming_capabilities=sorted(
                {
                    kind
                    for feature in self._features.values()
                    for kind in feature.incoming
                }
            ),
            outgoing_capabilities=sorted(
                {
                    kind
                    for feature in self._features.values()
                    for kind in feature.outgoing
                }
            ),
            on_device=self._on_device,
            on_packet=self._on_packet,
        )
        self._service = service
        try:
            await service.start()
        except BaseException:
            await self.stop()
            raise
        self._network = network

    async def stop(self):
        service = self._service
        if service is None:
            return
        self._network = None
        self._service = None
        pending = tuple(self._events.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._events.clear()
        try:
            await service.close()
        finally:
            await self.transfer_observer.flush()
            devices, self._devices = self._devices, {}
            for device_id in devices:
                for key in self._preferences.get(device_id, ()):
                    feature = self._features.get(key)
                    if feature is not None:
                        await self._notify(feature.on_disable, self, device_id)

    async def check_address(self, networks=None):
        address = self.address
        if address is None:
            return
        assigned = await asyncio.to_thread(is_address_assigned, address)
        if not assigned or (
            networks is not None
            and all(
                network.address != address for network in eligible_networks(networks)
            )
        ):
            await self.stop()
            self.error = (
                "Discovery stopped because the selected private network changed."
            )

    def snapshot(self, networks):
        devices = []
        if self._service is not None:
            for device in self._service.devices:
                row = asdict(device)
                row["features"] = {}
                if device.paired:
                    for key, feature in self._features.items():
                        enabled = self._enabled(device, key)
                        row["features"][key] = {
                            "title": feature.title,
                            "enabled": enabled,
                            "supported": self._supported(device, feature),
                            "state": feature.snapshot(device.device_id)
                            if enabled and feature.snapshot is not None
                            else None,
                        }
                devices.append(row)
        return {
            "running": self.address is not None,
            "address": self.address,
            "networks": [
                {
                    "name": network.name,
                    "address": network.address,
                    "warning": network.warning,
                }
                for network in eligible_networks(networks)
            ],
            "devices": devices,
            "error": self.error,
        }

    @staticmethod
    def _supported(device, feature):
        return (
            not (feature.incoming or feature.outgoing)
            or bool(set(feature.incoming).intersection(device.outgoing_capabilities))
            or bool(set(feature.outgoing).intersection(device.incoming_capabilities))
        )

    def _enabled(self, device, key):
        return device.paired and key in self._preferences.get(device.device_id, ())

    def _require_service(self):
        if self._service is None:
            raise ValueError("Start Android discovery first.")
        return self._service

    def _paired_device(self, device_id):
        for device in self._require_service().devices:
            if device.device_id == device_id and device.paired:
                return device
        raise ValueError("Pair with this device first.")

    async def _notify(self, callback, *args):
        try:
            await _call(callback, *args)
        except Exception:
            self.error = "A companion feature could not complete its operation."

    def _on_device(self, device):
        if self._service is None:
            return
        device_id = device.device_id
        previous = self._events.get(device_id)

        async def changed():
            if previous is not None:
                await previous
            async with self._notification_lock:
                self._devices[device_id] = device
                if not device.paired:
                    await self._clear_preferences(device_id)
                    return
                for key, feature in self._features.items():
                    if self._enabled(device, key):
                        await self._notify(feature.on_device, self, device)

        task = asyncio.create_task(changed())
        self._events[device_id] = task

        def finished(completed):
            if self._events.get(device_id) is completed:
                del self._events[device_id]
            if not completed.cancelled() and completed.exception() is not None:
                self.error = "Could not update companion device settings."

        task.add_done_callback(finished)

    async def _on_packet(self, device, packet):
        if self._service is None:
            return
        for key, feature in self._features.items():
            if self._enabled(device, key) and packet.type in feature.incoming:
                await self._notify(feature.on_packet, self, device, packet)

    async def _clear_preferences(self, device_id):
        keys = self._preferences.get(device_id)
        if keys is None:
            return
        values = dict(self._preferences)
        del values[device_id]
        self._preferences = values
        try:
            self._save_preferences(values)
        finally:
            for key in keys:
                feature = self._features.get(key)
                if feature is not None:
                    await self._notify(feature.on_disable, self, device_id)

    async def set_feature(self, device_id, key, enabled):
        async with self._notification_lock:
            device = self._paired_device(device_id)
            feature = self._features.get(key)
            if feature is None:
                raise ValueError("Unknown companion feature.")
            if enabled and not self._supported(device, feature):
                raise ValueError("This device does not support that feature.")
            keys = set(self._preferences.get(device_id, ()))
            if enabled == (key in keys):
                return
            values = dict(self._preferences)
            if enabled:
                keys.add(key)
            else:
                keys.discard(key)
            if keys:
                values[device_id] = sorted(keys)
            else:
                values.pop(device_id, None)
            self._save_preferences(values)
            self._preferences = values
            if enabled:
                await self._notify(feature.on_device, self, device)
            else:
                await self._notify(feature.on_disable, self, device_id)

    async def action(self, device_id, key, action, data):
        device = self._paired_device(device_id)
        feature = self._features.get(key)
        if feature is None or not self._enabled(device, key):
            raise ValueError("Enable the companion feature on this device first.")
        if not device.connected:
            raise ValueError("This device is offline.")
        await _call(feature.on_action, self, device, action, data)

    async def send_feature(self, device_id, key, packet):
        device = self._paired_device(device_id)
        feature = self._features.get(key)
        if (
            feature is None
            or not self._enabled(device, key)
            or packet.type not in feature.outgoing
        ):
            raise ValueError("Enable the companion feature on this device first.")
        await self.send(device_id, packet)

    async def send(self, device_id, packet):
        await self._require_service().send(device_id, packet)

    async def receive_payload(self, device_id, packet, sink):
        return await self._require_service().receive_payload(device_id, packet, sink)

    async def discover(self):
        await self._require_service().discover()

    async def request_pair(self, device_id):
        await self._require_service().request_pair(device_id)

    async def accept_pair(self, device_id):
        await self._require_service().accept_pair(device_id)

    async def reject_pair(self, device_id):
        await self._require_service().reject_pair(device_id)

    async def unpair(self, device_id):
        await self._require_service().unpair(device_id)
        async with self._notification_lock:
            await self._clear_preferences(device_id)
