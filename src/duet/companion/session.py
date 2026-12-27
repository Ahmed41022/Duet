"""Loop-owned state for one mutually encrypted companion connection."""

import asyncio
from dataclasses import dataclass, field
from typing import Literal

from .certificates import DeviceCertificate
from .packets import Packet, ProtocolError, capabilities, clean_name, identity_id
from .tls import TLSStream

PairingDirection = Literal["inbound", "outbound"]


@dataclass(frozen=True, slots=True)
class Device:
    device_id: str
    name: str
    device_type: str
    connected: bool
    paired: bool
    pairing: PairingDirection | None
    verification_code: str | None
    incoming_capabilities: frozenset[str]
    outgoing_capabilities: frozenset[str]


@dataclass(frozen=True, slots=True)
class PeerIdentity:
    device_id: str
    name: str
    device_type: str
    incoming: frozenset[str]
    outgoing: frozenset[str]

    @classmethod
    def read(cls, packet: Packet) -> "PeerIdentity":
        device_id = identity_id(packet)
        name = packet.body.get("deviceName")
        device_type = packet.body.get("deviceType")
        if not isinstance(name, str) or not isinstance(device_type, str):
            raise ProtocolError("Incomplete secure identity")
        if device_type not in {"desktop", "laptop", "phone", "tablet", "tv"}:
            device_type = "desktop"
        return cls(
            device_id,
            clean_name(name),
            device_type,
            capabilities(packet.body.get("incomingCapabilities")),
            capabilities(packet.body.get("outgoingCapabilities")),
        )


@dataclass(slots=True)
class PairingRequest:
    direction: PairingDirection
    timestamp: int
    expiry: asyncio.TimerHandle


@dataclass(slots=True)
class Session:
    peer: PeerIdentity
    certificate: DeviceCertificate
    host: str
    stream: TLSStream
    preferred: bool
    paired: bool
    advertised_port: int | None = None
    pending: PairingRequest | None = None
    packets: asyncio.Queue[Packet] = field(
        default_factory=lambda: asyncio.Queue(maxsize=16)
    )
    dispatching: Packet | None = None
    claimed_payload: bool = False
    payload_writer: asyncio.StreamWriter | None = None
    callback_worker: asyncio.Task | None = None

    def clear_pending(self) -> None:
        if self.pending is not None:
            self.pending.expiry.cancel()
            self.pending = None
