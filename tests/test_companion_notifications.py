import asyncio
from dataclasses import dataclass, replace

import pytest

from duet.companion import Packet
from duet.companion.notifications import NOTIFICATION, REPLY, REQUEST, features


@dataclass(frozen=True)
class Phone:
    device_id: str
    paired: bool = True
    connected: bool = True
    incoming_capabilities: tuple[str, ...] = (REQUEST,)


def notice(identity, **body):
    return Packet(NOTIFICATION, {"id": identity, "appName": "Generated Chat", **body})


class SimulatedPhoneLink:
    def __init__(self):
        self.packets = []

    async def send(self, device_id, packet):
        self.packets.append((device_id, packet))


def test_notification_receive_reply_dismiss_privacy_and_filtering():
    async def exercise():
        (feature,) = features()
        link = SimulatedPhoneLink()
        phone = Phone("generated-phone")
        other = Phone("other-phone")
        assert feature.incoming == (NOTIFICATION,)
        assert feature.outgoing == (REQUEST, REPLY)

        packet = notice(
            "generated-notice",
            title="Generated sender",
            text="Generated body",
            isClearable=True,
            requestReplyId="generated-reply",
        )
        feature.on_packet(link, replace(phone, paired=False), packet)
        assert feature.snapshot(phone.device_id)["rows"] == []
        feature.on_packet(link, phone, packet)
        initial = feature.snapshot(phone.device_id)
        (first,) = initial["rows"]
        assert initial["alert"] > 0
        assert first["title"] == first["text"] == ""
        assert not first["replyable"]
        assert "Generated sender" not in repr(initial)
        assert "generated-reply" not in repr(initial)
        assert feature.snapshot(other.device_id)["rows"] == []
        with pytest.raises(ValueError, match="does not currently accept"):
            await feature.on_action(
                link, phone, "reply", {"token": first["token"], "message": "Test"}
            )

        await feature.on_action(link, phone, "reveal", True)
        (visible,) = feature.snapshot(phone.device_id)["rows"]
        assert visible["text"] == "Generated body"
        assert visible["replyable"]
        await feature.on_action(
            link,
            phone,
            "reply",
            {"token": visible["token"], "message": " Generated reply "},
        )
        assert link.packets[-1] == (
            phone.device_id,
            Packet(
                REPLY,
                {"requestReplyId": "generated-reply", "message": "Generated reply"},
            ),
        )
        await feature.on_action(link, phone, "dismiss", {"token": visible["token"]})
        assert link.packets[-1] == (
            phone.device_id,
            Packet(REQUEST, {"cancel": "generated-notice"}),
        )
        assert feature.snapshot(phone.device_id)["rows"] == []

        feature.on_packet(link, phone, notice("to-cancel", silent=True))
        feature.on_packet(
            link, phone, Packet(NOTIFICATION, {"isCancel": True, "id": "to-cancel"})
        )
        assert feature.snapshot(phone.device_id)["rows"] == []
        await feature.on_action(link, phone, "block", "Generated Chat")
        feature.on_packet(
            link, phone, notice("blocked", title="Generated hidden title")
        )
        assert feature.snapshot(phone.device_id)["rows"] == []
        feature.on_packet(link, other, notice("blocked"))
        assert len(feature.snapshot(other.device_id)["rows"]) == 1
        await feature.on_action(link, phone, "unblock", "Generated Chat")
        feature.on_packet(link, phone, notice("unblocked"))
        assert len(feature.snapshot(phone.device_id)["rows"]) == 1

        feature.on_disable(link, phone.device_id)
        assert feature.snapshot(phone.device_id) == {
            "rows": [],
            "apps": [],
            "reveal": False,
            "alert": 0,
        }
        assert len(feature.snapshot(other.device_id)["rows"]) == 1

    asyncio.run(exercise())


def test_notification_reconnect_dedup_payload_bounds_and_stale_actions():
    async def exercise():
        (feature,) = features()
        link = SimulatedPhoneLink()
        phone = Phone("generated-phone")

        original = notice("same", title="first", isClearable=True)
        feature.on_packet(link, phone, original)
        state = feature.snapshot(phone.device_id)
        token = state["rows"][0]["token"]
        feature.on_packet(link, phone, original)
        assert feature.snapshot(phone.device_id) == state
        feature.on_packet(link, phone, notice("same", title="second"))
        with pytest.raises(ValueError, match="changed or was removed"):
            await feature.on_action(link, phone, "dismiss", {"token": token})
        assert link.packets == []

        await feature.on_device(link, replace(phone, connected=False))
        assert feature.snapshot(phone.device_id)["rows"] == []
        assert feature.snapshot(phone.device_id)["alert"] == 0
        feature.on_packet(link, phone, original)
        assert feature.snapshot(phone.device_id)["alert"] == 0
        assert len(feature.snapshot(phone.device_id)["rows"]) == 1

        feature.on_packet(link, phone, notice(["invalid"], isClearable=True))
        feature.on_packet(link, phone, notice("bad-cancel", isCancel="true"))
        feature.on_packet(link, phone, notice("empty", appName={}))
        assert len(feature.snapshot(phone.device_id)["rows"]) == 1

        await feature.on_action(link, phone, "reveal", True)
        for i in range(150):
            feature.on_packet(link, phone, notice(str(i), text="x" * 5000, silent=True))
        snapshot = feature.snapshot(phone.device_id)
        assert snapshot["alert"] == 0
        assert len(snapshot["rows"]) == 100
        assert len(snapshot["rows"][0]["text"]) == 4000

    asyncio.run(exercise())


def test_initial_list_requests_are_per_enabled_connection():
    async def exercise():
        (feature,) = features()
        link = SimulatedPhoneLink()
        phone = Phone("generated-phone")
        request = (phone.device_id, Packet(REQUEST, {"request": True}))
        await feature.on_device(link, replace(phone, incoming_capabilities=()))
        assert link.packets == []
        await feature.on_device(link, phone)
        await feature.on_device(link, phone)
        assert link.packets == [request]

        feature.on_packet(link, phone, notice("preexisting", silent=True))
        assert len(feature.snapshot(phone.device_id)["rows"]) == 1
        assert feature.snapshot(phone.device_id)["alert"] == 0
        feature.on_packet(
            link, phone, Packet(NOTIFICATION, {"id": "preexisting", "isCancel": True})
        )
        assert feature.snapshot(phone.device_id)["rows"] == []

        await feature.on_device(link, replace(phone, connected=False))
        await feature.on_device(link, phone)
        await feature.on_device(link, phone)
        assert link.packets == [request, request]
        feature.on_disable(link, phone.device_id)
        await feature.on_device(link, phone)
        assert link.packets == [request, request, request]

    asyncio.run(exercise())


def test_updated_timestamp_alerts_once_without_replaying_canceled_entries():
    (feature,) = features()
    link = SimulatedPhoneLink()
    phone = Phone("generated-phone")
    initial = notice("thread", text="Generated initial text", time="1000")
    feature.on_packet(link, phone, initial)
    initial_alert = feature.snapshot(phone.device_id)["alert"]
    update = notice("thread", text="Generated updated text", time="2000")
    feature.on_packet(link, phone, update)
    alert = feature.snapshot(phone.device_id)["alert"]
    assert alert > initial_alert
    feature.on_packet(link, phone, update)
    assert feature.snapshot(phone.device_id)["alert"] == alert
    feature.on_packet(
        link, phone, Packet(NOTIFICATION, {"id": "thread", "isCancel": True})
    )
    assert feature.snapshot(phone.device_id)["alert"] == 0
