"""Bounded KDE Connect JSON packet framing and identity validation."""

import json
import re
from dataclasses import dataclass
from time import time

IDENTITY = "kdeconnect.identity"
PAIR = "kdeconnect.pair"
MAX_PACKET = 256 * 1024
MAX_DISCOVERY = 4096
PROTOCOL_VERSION = 8
DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{32,38}")
PACKET_TYPE = re.compile(r"kdeconnect(?:\.[a-z_]+)+")
_FORBIDDEN_NAME = frozenset("\"',;:.!?()[]<>")


class ProtocolError(ValueError):
    """The peer sent invalid or unauthorized protocol data."""


def clean_name(value: str) -> str:
    return (
        "".join(
            char for char in value if char.isprintable() and char not in _FORBIDDEN_NAME
        )[:32].strip()
        or "Unknown device"
    )


@dataclass(frozen=True, slots=True)
class Packet:
    type: str
    body: dict
    payload_size: int | None = None
    payload_transfer_info: dict | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.type, str)
            or len(self.type) > 128
            or not PACKET_TYPE.fullmatch(self.type)
            or not isinstance(self.body, dict)
        ):
            raise ProtocolError("Invalid packet type or body")
        if self.payload_size is not None or self.payload_transfer_info is not None:
            if (
                type(self.payload_size) is not int
                or not 0 <= self.payload_size < 2**63
                or not isinstance(self.payload_transfer_info, dict)
            ):
                raise ProtocolError("Invalid payload metadata")

    def encode(self) -> bytes:
        data = {"id": int(time() * 1000), "type": self.type, "body": self.body}
        if self.payload_size is not None:
            data["payloadSize"] = self.payload_size
            data["payloadTransferInfo"] = self.payload_transfer_info
        frame = (
            json.dumps(data, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode()
        if len(frame) > MAX_PACKET:
            raise ProtocolError("Packet exceeds the framing limit")
        return frame

    @classmethod
    def decode(cls, frame: bytes) -> "Packet":
        if not frame or len(frame) > MAX_PACKET:
            raise ProtocolError("Packet exceeds the framing limit or is empty")
        try:
            data = json.loads(frame.decode("utf-8"), parse_constant=_invalid_constant)
            if not isinstance(data, dict):
                raise ProtocolError("Invalid packet envelope")
            has_payload = "payloadSize" in data or "payloadTransferInfo" in data
            if has_payload and (
                data.get("payloadSize") is None
                or data.get("payloadTransferInfo") is None
            ):
                raise ProtocolError("Incomplete payload metadata")
            return cls(
                data.get("type"),
                data.get("body"),
                data.get("payloadSize"),
                data.get("payloadTransferInfo"),
            )
        except (ValueError, RecursionError) as exc:
            raise ProtocolError("Invalid JSON packet") from exc


def _invalid_constant(_: str) -> None:
    raise ProtocolError("Non-finite JSON number")


def identity_id(packet: Packet) -> str:
    body = packet.body
    device_id = body.get("deviceId")
    if (
        packet.type != IDENTITY
        or packet.payload_size is not None
        or body.get("protocolVersion") != PROTOCOL_VERSION
        or type(body.get("protocolVersion")) is not int
        or not isinstance(device_id, str)
        or not DEVICE_ID.fullmatch(device_id)
    ):
        raise ProtocolError("Invalid or unsupported identity")
    return device_id


def capabilities(values: object) -> frozenset[str]:
    if not isinstance(values, (tuple, list, set, frozenset)) or len(values) > 256:
        raise ProtocolError("Invalid capabilities")
    if any(
        not isinstance(value, str)
        or len(value) > 128
        or not PACKET_TYPE.fullmatch(value)
        for value in values
    ):
        raise ProtocolError("Invalid capability type")
    return frozenset(values) - {IDENTITY, PAIR}
