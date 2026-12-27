"""In-memory Android notification sync and reply routing."""

from collections import OrderedDict
from dataclasses import dataclass, field, replace
from itertools import count

from duet.companion import Packet
from duet.companion_desktop import CompanionFeature

NOTIFICATION = "kdeconnect.notification"
REQUEST = "kdeconnect.notification.request"
REPLY = "kdeconnect.notification.reply"
_MAX_ROWS = 100
_MAX_SEEN = 512
_MAX_APPS = 128
_MAX_ID = 1024
_MAX_REPLY = 4000


def _identity(value):
    if not isinstance(value, str) or not 0 < len(value) <= _MAX_ID:
        return None
    if any(not ch.isprintable() for ch in value):
        return None
    return value


def _display(value, limit):
    if not isinstance(value, str):
        return ""
    return "".join(
        ch for ch in value[:limit] if ch.isprintable() or ch in "\n\t"
    ).strip()


@dataclass(frozen=True)
class _Notification:
    token: int
    app: str
    title: str
    text: str
    clearable: bool
    reply_id: str | None


@dataclass
class _DeviceState:
    rows: OrderedDict = field(default_factory=OrderedDict)
    seen: OrderedDict = field(default_factory=OrderedDict)
    apps: OrderedDict = field(default_factory=OrderedDict)
    blocked: set = field(default_factory=set)
    reveal: bool = False
    alert: int = 0
    requested: bool = False
    alert_identity: str | None = None

    def discard(self, identity):
        self.rows.pop(identity, None)
        if self.alert_identity == identity:
            self.alert = 0
            self.alert_identity = None


def _remember(mapping, key, limit):
    mapping[key] = None
    mapping.move_to_end(key)
    while len(mapping) > limit:
        mapping.popitem(last=False)


class Notifications:
    """Accept notifications from enabled, paired devices only."""

    def __init__(self):
        self._devices = {}
        self._counter = count(1)

    async def on_device(self, controller, device):
        if not device.paired:
            return
        state = self._devices.setdefault(device.device_id, _DeviceState())
        if not device.connected:
            state.rows.clear()
            state.alert = 0
            state.alert_identity = None
            state.requested = False
        elif not state.requested and REQUEST in device.incoming_capabilities:
            # The legacy request also covers explicit opt-in on an existing link.
            state.requested = True
            try:
                await controller.send(
                    device.device_id, Packet(REQUEST, {"request": True})
                )
            except (OSError, ValueError):
                # Android also sends its initial list as part of connecting.
                pass

    def on_disable(self, _controller, device_id):
        self._devices.pop(device_id, None)

    def on_packet(self, _controller, device, packet):
        if not device.paired or not device.connected or packet.type != NOTIFICATION:
            return
        body = packet.body
        identity = _identity(body.get("id"))
        if identity is None or (
            "isCancel" in body and type(body["isCancel"]) is not bool
        ):
            return
        state = self._devices.setdefault(device.device_id, _DeviceState())
        if body.get("isCancel") is True:
            state.discard(identity)
            return
        app = " ".join(_display(body.get("appName"), 160).split())
        if not app:
            return
        _remember(state.apps, app, _MAX_APPS)
        time = body.get("time")
        timestamp = (
            int(time)
            if isinstance(time, str)
            and 0 < len(time) <= 16
            and time.isascii()
            and time.isdecimal()
            else 0
        )
        prior_time = state.seen.get(identity)
        _remember(state.seen, identity, _MAX_SEEN)
        state.seen[identity] = max(timestamp, prior_time or 0)
        is_new = prior_time is None or (prior_time > 0 and timestamp > prior_time)
        if app in state.blocked:
            state.discard(identity)
            return
        title = _display(body.get("title"), 320)
        message = _display(body.get("text"), 4000)
        if not title and not message:
            message = _display(body.get("ticker"), 4000)
        row = _Notification(
            token=next(self._counter),
            app=app,
            title=title,
            text=message,
            clearable=body.get("isClearable") is True,
            reply_id=_identity(body.get("requestReplyId")),
        )
        previous = state.rows.get(identity)
        if previous is not None and previous == replace(row, token=previous.token):
            return
        state.rows[identity] = row
        state.rows.move_to_end(identity)
        while len(state.rows) > _MAX_ROWS:
            state.rows.popitem(last=False)
        if is_new and body.get("silent", False) is False:
            state.alert = row.token
            state.alert_identity = identity

    def snapshot(self, device_id):
        state = self._devices.get(device_id)
        if state is None:
            return {"rows": [], "apps": [], "reveal": False, "alert": 0}
        return {
            "rows": [
                {
                    "token": row.token,
                    "app": row.app,
                    "title": row.title if state.reveal else "",
                    "text": row.text if state.reveal else "",
                    "clearable": row.clearable,
                    "replyable": state.reveal and row.reply_id is not None,
                }
                for row in reversed(state.rows.values())
            ],
            "apps": [
                {"name": app, "blocked": app in state.blocked}
                for app in sorted(state.apps.keys() | state.blocked, key=str.casefold)
            ],
            "reveal": state.reveal,
            "alert": state.alert,
        }

    async def on_action(self, controller, device, action, data):
        if not device.paired or not device.connected:
            raise ValueError("This phone is offline.")
        state = self._devices.setdefault(device.device_id, _DeviceState())
        if action == "reveal" and type(data) is bool:
            state.reveal = data
            return
        if action in {"block", "unblock"}:
            if not isinstance(data, str):
                raise ValueError("Select an app first.")
            if action == "unblock" and data in state.blocked:
                state.blocked.remove(data)
                return
            if action == "block" and data in state.apps:
                if len(state.blocked) >= _MAX_APPS and data not in state.blocked:
                    raise ValueError("Allow an app before blocking another.")
                state.blocked.add(data)
                for identity, row in tuple(state.rows.items()):
                    if row.app == data:
                        state.discard(identity)
                return
            raise ValueError("Select an available app.")

        if action not in {"dismiss", "reply"} or not isinstance(data, dict):
            raise ValueError("Unknown notification action.")
        token = data.get("token")
        if type(token) is not int:
            raise ValueError("Select a notification first.")
        for identity, row in state.rows.items():
            if row.token == token:
                break
        else:
            raise ValueError("This notification has changed or was removed.")

        if action == "dismiss":
            if not row.clearable:
                raise ValueError("Android marked this notification as persistent.")
            packet = Packet(REQUEST, {"cancel": identity})
        else:
            message = data.get("message")
            if not state.reveal or row.reply_id is None:
                raise ValueError("This notification does not currently accept replies.")
            if not isinstance(message, str) or len(message) > _MAX_REPLY:
                raise ValueError("Enter a reply of up to 4,000 characters.")
            message = message.strip()
            if not message or any(ord(ch) < 32 and ch not in "\n\t" for ch in message):
                raise ValueError("Enter a reply of up to 4,000 characters.")
            packet = Packet(REPLY, {"requestReplyId": row.reply_id, "message": message})

        try:
            await controller.send(device.device_id, packet)
        except (OSError, ValueError):
            raise ValueError(
                "Could not send the notification action to Android."
            ) from None
        if action == "dismiss" and state.rows.get(identity) is row:
            state.discard(identity)


def features():
    feature = Notifications()
    return (
        CompanionFeature(
            key="notifications",
            title="Notifications",
            incoming=(NOTIFICATION,),
            outgoing=(REQUEST, REPLY),
            on_packet=feature.on_packet,
            on_device=feature.on_device,
            on_disable=feature.on_disable,
            on_action=feature.on_action,
            snapshot=feature.snapshot,
        ),
    )
