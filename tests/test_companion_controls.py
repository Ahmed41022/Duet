import asyncio
from dataclasses import replace

from duet.companion import Device, Packet
from duet.companion.controls import (
    BATTERY,
    BATTERY_REQUEST,
    FIND,
    MPRIS,
    MPRIS_REQUEST,
    features,
)
from duet.companion.media import PC_PLAYER, Playback, _Playerctl, _WindowsMedia


class SimulatedPeer:
    def __init__(self):
        self.sent = []

    async def send(self, device_id, packet):
        self.sent.append((device_id, Packet.decode(packet.encode())))


class FakeMedia:
    available = True

    def __init__(self):
        self.commands = []
        self.playing = False

    async def status(self):
        return Playback(self.playing, True, True, True)

    async def control(self, action):
        self.commands.append(action)
        self.playing = action == "Play"


def phone(device_id="phone"):
    return Device(
        device_id,
        "Phone",
        "phone",
        True,
        True,
        None,
        None,
        frozenset({BATTERY_REQUEST, FIND, MPRIS, MPRIS_REQUEST}),
        frozenset({BATTERY, FIND, MPRIS, MPRIS_REQUEST}),
    )


def test_status_validates_updates_and_reports_charging_and_low_per_device():
    async def check():
        peer = SimulatedPeer()
        status, _, _ = features(FakeMedia())
        first, other = phone(), phone("other")
        await status.on_device(peer, first)
        await status.on_device(peer, first)
        assert peer.sent == [
            (first.device_id, Packet(BATTERY_REQUEST, {"request": True}))
        ]

        def update(device, level, charging, threshold=0):
            body = {
                "currentCharge": level,
                "isCharging": charging,
                "thresholdEvent": threshold,
            }
            status.on_packet(peer, device, Packet(BATTERY, body))

        update(first, 35, False)
        update(other, 80, True)
        assert status.snapshot(first.device_id)["charging"] is False
        assert status.snapshot(other.device_id)["level"] == 80
        update(first, 35, True)
        charge = status.snapshot(first.device_id)
        assert charge["notice"] == "Charging started."
        update(first, 16, True, 1)
        low = status.snapshot(first.device_id)
        assert low["low"] and low["notice_id"] != charge["notice_id"]
        update(first, True, False)
        update(first, 101, False)
        update(replace(first, paired=False), 1, False)
        assert status.snapshot(first.device_id) == low
        status.on_disable(peer, first.device_id)
        assert status.snapshot(first.device_id) == {}
        assert status.snapshot(other.device_id)["level"] == 80

    asyncio.run(check())


def test_find_requests_toggle_dismiss_expire_and_stay_scoped(monkeypatch):
    async def check():
        now = 1000.0
        monkeypatch.setattr("duet.companion.controls.time.monotonic", lambda: now)
        peer = SimulatedPeer()
        _, find, _ = features(FakeMedia())
        first, other = phone(), phone("other")
        request = Packet(FIND, {})
        await find.on_action(peer, first, "ring", None)
        assert peer.sent == [(first.device_id, request)]
        find.on_packet(peer, first, request)
        target = find.snapshot(first.device_id)["request_id"]
        find.on_packet(peer, other, request)
        await find.on_action(peer, first, "dismiss", target + 1)
        assert find.snapshot(first.device_id)["request_id"] == target
        await find.on_action(peer, first, "dismiss", target)
        assert find.snapshot(first.device_id) == {}
        assert find.snapshot(other.device_id)
        find.on_packet(peer, other, request)
        assert find.snapshot(other.device_id) == {}
        find.on_packet(peer, first, request)
        now += 31
        assert find.snapshot(first.device_id) == {}

    asyncio.run(check())


def test_mpris_controls_exact_devices_and_limits_pc_actions():
    async def check():
        first, other = phone(), phone("other")
        peer, platform = SimulatedPeer(), FakeMedia()
        _, _, media = features(platform)
        await media.on_device(peer, first)
        assert (
            first.device_id,
            Packet(MPRIS_REQUEST, {"requestPlayerList": True}),
        ) in peer.sent
        await media.on_packet(
            peer, first, Packet(MPRIS, {"playerList": ["Local radio", None]})
        )
        await media.on_packet(
            peer, first, Packet(MPRIS, {"player": "Local radio", "canGoNext": False})
        )
        await media.on_action(peer, first, "Next", "Local radio")
        await media.on_action(peer, other, "Play", "Local radio")
        assert not any(packet.body.get("action") for _, packet in peer.sent)
        await media.on_action(peer, first, "Pause", "Local radio")
        assert peer.sent[-1] == (
            first.device_id,
            Packet(MPRIS_REQUEST, {"player": "Local radio", "action": "Pause"}),
        )

        for body in (
            {"player": PC_PLAYER, "action": "Stop"},
            {"player": PC_PLAYER, "action": ["Play"]},
            {"player": PC_PLAYER, "setVolume": 1, "SetPosition": 100},
            {"player": "other", "action": "Play"},
        ):
            await media.on_packet(peer, first, Packet(MPRIS_REQUEST, body))
        assert platform.commands == []
        await media.on_packet(
            peer, first, Packet(MPRIS_REQUEST, {"player": PC_PLAYER, "action": "Play"})
        )
        assert platform.commands == ["Play"]
        assert peer.sent[-1][0] == first.device_id
        assert peer.sent[-1][1].body["isPlaying"] is True
        await media.on_disable(peer, first.device_id)
        assert media.snapshot(first.device_id)["players"] == []
        assert media.snapshot(other.device_id)["players"] == []

    asyncio.run(check())


def test_platform_bridges_use_only_fixed_playback_operations(monkeypatch):
    async def check():
        calls = []

        class FakeProcess:
            returncode = 0

            async def communicate(self):
                return b"Playing\n", b""

        async def launch(*args, **kwargs):
            calls.append(args)
            return FakeProcess()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        linux = _Playerctl("/usr/bin/playerctl")
        assert (await linux.status()).playing
        await linux.control("Next")
        await linux.control("Play; echo unsafe")
        assert calls == [
            ("/usr/bin/playerctl", "status"),
            ("/usr/bin/playerctl", "next"),
        ]

        class MediaSession:
            async def try_play_async(self):
                calls.append("play")

            async def try_pause_async(self):
                calls.append("pause")

            async def try_skip_next_async(self):
                calls.append("next")

            async def try_toggle_play_pause_async(self):
                calls.append("toggle")

        class Manager:
            @staticmethod
            async def request_async():
                return Manager()

            def get_current_session(self):
                return MediaSession()

        windows = _WindowsMedia(Manager, "playing")
        await windows.control("Pause")
        await windows.control("Stop")
        assert calls[-1] == "pause"
        assert len(calls) == 3

    asyncio.run(check())
