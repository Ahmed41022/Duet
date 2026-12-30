"""Battery, find-device and MPRIS features for paired companions."""

from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from duet.companion import Packet
from duet.companion.media import ACTION_FLAGS, PC_PLAYER, MediaBridge, media_bridge

if TYPE_CHECKING:
    from duet.companion import Device
    from duet.companion_desktop import CompanionFeature, DesktopCompanion

BATTERY = "kdeconnect.battery"
BATTERY_REQUEST = "kdeconnect.battery.request"
FIND = "kdeconnect.findmyphone.request"
MPRIS = "kdeconnect.mpris"
MPRIS_REQUEST = "kdeconnect.mpris.request"

_RING_SECONDS = 30
_MAX_PLAYERS = 32


def _can_receive(device: Device, packet_type: str) -> bool:
    return (
        device.connected
        and device.paired
        and packet_type in device.incoming_capabilities
    )


def _valid(device: Device, packet: Packet) -> bool:
    return device.connected and device.paired and packet.payload_size is None


def _player_name(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 160 and value.isprintable()


@dataclass
class _Battery:
    level: int
    charging: bool
    low: bool
    notice_id: int | None = None
    notice: str = ""


class _Status:
    def __init__(self) -> None:
        self._online: set[str] = set()
        self._batteries: dict[str, _Battery] = {}
        self._notices = itertools.count(1)

    async def changed(self, controller: DesktopCompanion, device: Device) -> None:
        if not device.connected:
            self.disable(controller, device.device_id)
        elif device.device_id not in self._online:
            self._online.add(device.device_id)
            if _can_receive(device, BATTERY_REQUEST):
                await controller.send(
                    device.device_id, Packet(BATTERY_REQUEST, {"request": True})
                )

    def disable(self, controller: DesktopCompanion, device_id: str) -> None:
        self._online.discard(device_id)
        self._batteries.pop(device_id, None)

    def packet(
        self, controller: DesktopCompanion, device: Device, packet: Packet
    ) -> None:
        if not _valid(device, packet):
            return
        level = packet.body.get("currentCharge")
        charging = packet.body.get("isCharging")
        threshold = packet.body.get("thresholdEvent")
        if (
            type(level) is not int
            or not -1 <= level <= 100
            or type(charging) is not bool
        ):
            return
        low = level != -1 and (level <= 15 or type(threshold) is int and threshold == 1)
        previous = self._batteries.get(device.device_id)
        current = _Battery(level, charging, low)
        if previous is not None:
            current.notice_id = previous.notice_id
            current.notice = previous.notice
        if low and (previous is None or not previous.low):
            current.notice = f"Low battery ({level}%)."
            current.notice_id = next(self._notices)
        elif (
            level != -1
            and previous is not None
            and (previous.level != -1 and previous.charging != charging)
        ):
            current.notice = "Charging started." if charging else "Charging stopped."
            current.notice_id = next(self._notices)
        self._batteries[device.device_id] = current

    def snapshot(self, device_id: str) -> dict:
        battery = self._batteries.get(device_id)
        if battery is None:
            return {}
        return {
            "level": battery.level,
            "charging": battery.charging,
            "low": battery.low,
            "notice": battery.notice,
            "notice_id": battery.notice_id,
        }


class _Find:
    def __init__(self) -> None:
        self._active: dict[str, tuple[int, float]] = {}
        self._requests = itertools.count(1)

    def changed(self, controller: DesktopCompanion, device: Device) -> None:
        if not device.connected:
            self.disable(controller, device.device_id)

    def disable(self, controller: DesktopCompanion, device_id: str) -> None:
        self._active.pop(device_id, None)

    def packet(
        self, controller: DesktopCompanion, device: Device, packet: Packet
    ) -> None:
        if not _valid(device, packet) or packet.body:
            return
        if self.snapshot(device.device_id).get("request_id") is not None:
            self._active.pop(device.device_id)
        else:
            self._active[device.device_id] = (
                next(self._requests),
                time.monotonic() + _RING_SECONDS,
            )

    def snapshot(self, device_id: str) -> dict:
        active = self._active.get(device_id)
        return (
            {"request_id": active[0]} if active and time.monotonic() < active[1] else {}
        )

    async def action(
        self, controller: DesktopCompanion, device: Device, action: str, data: object
    ) -> None:
        if action == "ring" and _can_receive(device, FIND):
            await controller.send(device.device_id, Packet(FIND, {}))
        elif action == "dismiss" and data == self.snapshot(device.device_id).get(
            "request_id"
        ):
            self.disable(controller, device.device_id)


class _Media:
    def __init__(self, platform: MediaBridge) -> None:
        self._platform = platform
        self._online: set[str] = set()
        self._players: dict[str, dict[str, dict]] = {}
        self._pending: dict[str, set[asyncio.Task]] = {}

    async def changed(self, controller: DesktopCompanion, device: Device) -> None:
        device_id = device.device_id
        if not device.connected:
            await self.disable(controller, device_id)
            return
        if device_id in self._online:
            return
        self._online.add(device_id)
        if _can_receive(device, MPRIS_REQUEST):
            await controller.send(
                device_id, Packet(MPRIS_REQUEST, {"requestPlayerList": True})
            )
        if _can_receive(device, MPRIS):
            await self._publish_players(controller, device_id)

    async def disable(self, controller: DesktopCompanion, device_id: str) -> None:
        self._online.discard(device_id)
        self._players.pop(device_id, None)
        tasks = self._pending.pop(device_id, ())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _publish_players(
        self, controller: DesktopCompanion, device_id: str
    ) -> None:
        await controller.send(
            device_id,
            Packet(
                MPRIS,
                {
                    "playerList": [PC_PLAYER] if self._platform.available else [],
                    "supportAlbumArtPayload": False,
                },
            ),
        )

    async def packet(
        self, controller: DesktopCompanion, device: Device, packet: Packet
    ) -> None:
        if not _valid(device, packet):
            return
        if packet.type == MPRIS:
            await self._read_players(controller, device, packet.body)
        elif packet.type == MPRIS_REQUEST and _can_receive(device, MPRIS):
            await self._pc_request(controller, device.device_id, packet.body)

    async def _read_players(
        self, controller: DesktopCompanion, device: Device, body: dict
    ) -> None:
        device_id = device.device_id
        names = body.get("playerList")
        if isinstance(names, list):
            previous = self._players.get(device_id, {})
            players = {
                name: previous.get(name, {})
                for name in names[:_MAX_PLAYERS]
                if _player_name(name)
            }
            self._players[device_id] = players
            if _can_receive(device, MPRIS_REQUEST):
                for name in players.keys() - previous.keys():
                    await controller.send(
                        device_id,
                        Packet(
                            MPRIS_REQUEST, {"player": name, "requestNowPlaying": True}
                        ),
                    )
            return
        player = body.get("player")
        current = self._players.get(device_id, {})
        if _player_name(player) and player in current:
            current[player].update(
                {
                    field: body[field]
                    for field in (*ACTION_FLAGS.values(), "isPlaying")
                    if type(body.get(field)) is bool
                }
            )

    async def _pc_request(
        self, controller: DesktopCompanion, device_id: str, body: dict
    ) -> None:
        if body.get("requestPlayerList") is True:
            await self._publish_players(controller, device_id)
            return
        if body.get("player") != PC_PLAYER or not self._platform.available:
            return
        action = body.get("action")
        allowed = isinstance(action, str) and (
            action in ACTION_FLAGS or action == "PlayPause"
        )
        if not allowed and body.get("requestNowPlaying") is not True:
            return

        async def perform() -> None:
            if allowed:
                await asyncio.wait_for(self._platform.control(action), timeout=4)
            state = await asyncio.wait_for(self._platform.status(), timeout=4)
            payload = (
                state.packet_body()
                if state
                else {
                    "player": PC_PLAYER,
                    "canPlay": False,
                    "canPause": False,
                    "canGoNext": False,
                    "isPlaying": False,
                }
            )
            await controller.send(device_id, Packet(MPRIS, payload))

        tasks = self._pending.setdefault(device_id, set())
        task = asyncio.create_task(perform())
        tasks.add(task)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                if not task.cancelling():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
        finally:
            tasks.discard(task)
            if not tasks and self._pending.get(device_id) is tasks:
                self._pending.pop(device_id)

    def snapshot(self, device_id: str) -> dict:
        return {
            "players": [
                {"name": name, **status}
                for name, status in self._players.get(device_id, {}).items()
            ],
            "pc_media": self._platform.available,
        }

    async def action(
        self, controller: DesktopCompanion, device: Device, action: str, data: object
    ) -> None:
        if not _can_receive(device, MPRIS_REQUEST):
            return
        if action == "refresh":
            await controller.send(
                device.device_id, Packet(MPRIS_REQUEST, {"requestPlayerList": True})
            )
            return
        players = self._players.get(device.device_id, {})
        if (
            action in ACTION_FLAGS
            and _player_name(data)
            and data in players
            and players[data].get(ACTION_FLAGS[action], True)
        ):
            await controller.send(
                device.device_id,
                Packet(MPRIS_REQUEST, {"player": data, "action": action}),
            )


def features(platform: MediaBridge | None = None) -> tuple[CompanionFeature, ...]:
    from duet.companion_desktop import CompanionFeature

    status = _Status()
    find = _Find()
    media = _Media(platform if platform is not None else media_bridge())
    return (
        CompanionFeature(
            "status",
            "Phone status",
            incoming=(BATTERY,),
            outgoing=(BATTERY_REQUEST,),
            on_packet=status.packet,
            on_device=status.changed,
            on_disable=status.disable,
            snapshot=status.snapshot,
        ),
        CompanionFeature(
            "find",
            "Find devices",
            incoming=(FIND,),
            outgoing=(FIND,),
            on_packet=find.packet,
            on_device=find.changed,
            on_disable=find.disable,
            on_action=find.action,
            snapshot=find.snapshot,
        ),
        CompanionFeature(
            "media",
            "Media controls",
            incoming=(MPRIS, MPRIS_REQUEST),
            outgoing=(MPRIS, MPRIS_REQUEST),
            on_packet=media.packet,
            on_device=media.changed,
            on_disable=media.disable,
            on_action=media.action,
            snapshot=media.snapshot,
        ),
    )
