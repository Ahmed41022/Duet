"""KDE Connect discovery, authenticated sessions, pairing and packet dispatch."""

import asyncio
import inspect
import logging
import socket
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from pathlib import Path
from time import time

from OpenSSL import SSL

from .certificates import DeviceCertificate, Pins, load_identity, verification_code
from .lan import (
    CONTROL_PORTS,
    DISCOVERY_PORT,
    PAYLOAD_PORTS,
    Discovery,
    enable_keepalive,
    select_lan,
)
from .packets import (
    IDENTITY,
    MAX_DISCOVERY,
    PAIR,
    PROTOCOL_VERSION,
    Packet,
    ProtocolError,
    capabilities,
    clean_name,
    identity_id,
)
from .session import Device, PairingDirection, PairingRequest, PeerIdentity, Session
from .tls import CHUNK, HANDSHAKE_TIMEOUT, IO_TIMEOUT, TLSStream, tls_context

_DISCOVERY_INTERVAL = 15
_PAIR_TIMEOUT = 30
_CLOCK_SKEW = 30 * 60
_MAX_CONNECTIONS = 32
_LINK_ERRORS = (EOFError, OSError, ValueError, SSL.Error)


class Companion:
    """Call this service on a single asyncio loop and opt in with start()."""

    def __init__(
        self,
        state_dir: Path,
        device_name: str,
        *,
        incoming_capabilities: Iterable[str] = (),
        outgoing_capabilities: Iterable[str] = (),
        on_device: Callable[[Device], None] | None = None,
        on_packet: Callable[[Device, Packet], Awaitable[None] | None] | None = None,
        bind_address: str | None = None,
        discovery_port: int = DISCOVERY_PORT,
        tcp_port: int | None = None,
        discovery_targets: Iterable[tuple[str, int]] | None = None,
    ) -> None:
        self._directory = state_dir
        self._name = clean_name(device_name)
        self._incoming = capabilities(tuple(incoming_capabilities))
        self._outgoing = capabilities(tuple(outgoing_capabilities))
        self._on_device = on_device
        self._on_packet = on_packet
        self._bind_address = bind_address
        self._discovery_port = discovery_port
        self._requested_tcp_port = tcp_port
        self._requested_targets = (
            None if discovery_targets is None else tuple(discovery_targets)
        )
        self._pins = Pins(state_dir)
        self._records: dict[str, Device] = {}
        self._sessions: dict[str, Session] = {}
        self._links: set[asyncio.Task] = set()
        self._dialing: set[str] = set()
        self._accepting: set[str] = set()
        self._paired_endpoints: dict[str, tuple[str, int]] = {}
        self._server: asyncio.Server | None = None
        self._udp: list[asyncio.DatagramTransport] = []
        self._udp_send: socket.socket | None = None
        self._heartbeat: asyncio.Task | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._running = False

    @property
    def devices(self) -> tuple[Device, ...]:
        return tuple(self._records.values())

    @property
    def tcp_port(self) -> int:
        if self._server is None:
            raise RuntimeError("Companion is stopped")
        return self._server.sockets[0].getsockname()[1]

    @property
    def device_id(self) -> str:
        return self._identity.device.device_id

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._running:
                return
            self._lan = await asyncio.to_thread(select_lan, self._bind_address)
            self._identity = await asyncio.to_thread(load_identity, self._directory)
            self._tls = tls_context(self._identity)
            offline = await asyncio.to_thread(lambda: tuple(self._pins.peers()))
            self._records = {
                device_id: Device(
                    device_id,
                    name,
                    device_type,
                    False,
                    True,
                    None,
                    None,
                    frozenset(),
                    frozenset(),
                )
                for device_id, name, device_type in offline
            }
            self._targets = self._requested_targets
            if self._targets is None:
                host = (
                    self._lan.address
                    if self._lan.loopback
                    else str(self._lan.subnet.broadcast_address)
                )
                self._targets = ((host, self._discovery_port),)
            for host, port in self._targets:
                if (
                    not self._lan.allows(host)
                    and host != str(self._lan.subnet.broadcast_address)
                    or not 1 <= port <= 65535
                ):
                    raise ValueError("Discovery target must belong to the private LAN")
            if not self._lan.loopback and (
                self._discovery_port != DISCOVERY_PORT
                or (
                    self._requested_tcp_port is not None
                    and self._requested_tcp_port not in CONTROL_PORTS
                )
            ):
                raise ValueError("Companion requires standard KDE Connect LAN ports")

            try:
                self._server = await self._listen()
                await self._listen_udp(self._lan.address)
                broadcast = str(self._lan.subnet.broadcast_address)
                if broadcast != self._lan.address:
                    try:
                        await self._listen_udp(broadcast, broadcast=True)
                    except OSError:
                        # Some operating systems cannot bind the directed broadcast.
                        # Outbound announcements can still elicit TCP connections.
                        pass
                self._udp_send = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self._udp_send.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                self._udp_send.setblocking(False)
                self._udp_send.bind((self._lan.address, 0))
                self._running = True
                await self.discover()
                self._heartbeat = asyncio.create_task(self._maintain())
                for device in tuple(self._records.values()):
                    if not device.connected:
                        self._notify(device)
            except BaseException:
                await self._stop()
                raise

    async def _listen_udp(self, host: str, *, broadcast: bool = False) -> None:
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: Discovery(self._datagram),
            local_addr=(host, self._discovery_port),
            family=socket.AF_INET,
            allow_broadcast=broadcast,
        )
        self._udp.append(transport)

    async def _listen(self) -> asyncio.Server:
        ports = (
            CONTROL_PORTS
            if self._requested_tcp_port is None
            else (self._requested_tcp_port,)
        )
        error = None
        for port in ports:
            try:
                return await asyncio.start_server(
                    self._accept,
                    self._lan.address,
                    port,
                    family=socket.AF_INET,
                    limit=MAX_DISCOVERY,
                    backlog=_MAX_CONNECTIONS,
                )
            except OSError as exc:
                error = exc
        raise OSError("No KDE Connect TCP port is available") from error

    async def close(self) -> None:
        async with self._lifecycle_lock:
            await self._stop()

    async def _stop(self) -> None:
        self._running = False
        for transport in self._udp:
            transport.close()
        self._udp.clear()
        if self._udp_send is not None:
            self._udp_send.close()
            self._udp_send = None
        if self._server is not None:
            self._server.close()
        tasks = set(self._links)
        if self._heartbeat is not None:
            tasks.add(self._heartbeat)
            self._heartbeat = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._dialing.clear()
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None

    async def discover(self) -> None:
        """Announce this device on its selected LAN."""
        if not self._running or self._udp_send is None:
            raise ProtocolError("Companion is stopped")
        packet = self._identity_packet(tcpPort=self.tcp_port).encode()
        for address in self._targets:
            await asyncio.get_running_loop().sock_sendto(
                self._udp_send, packet, address
            )

    async def _maintain(self) -> None:
        while True:
            await asyncio.sleep(_DISCOVERY_INTERVAL)
            try:
                await self.discover()
            except OSError:
                # The interface may be temporarily unavailable. Retry on the next cycle.
                pass
            for device_id, (host, port) in tuple(self._paired_endpoints.items()):
                self._dial(device_id, host, port)

    def _identity_packet(self, **fields) -> Packet:
        return Packet(
            IDENTITY,
            {"deviceId": self.device_id, "protocolVersion": PROTOCOL_VERSION, **fields},
        )

    def _datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        host = addr[0]
        if not self._running or len(data) > MAX_DISCOVERY or not self._lan.allows(host):
            return
        try:
            packet = Packet.decode(data)
            device_id = identity_id(packet)
            port = packet.body.get("tcpPort")
            if type(port) is not int or not self._valid_port(port, CONTROL_PORTS):
                return
        except ProtocolError:
            return
        self._dial(device_id, host, port)

    def _valid_port(self, port: int, permitted: range) -> bool:
        return port in permitted or (self._lan.loopback and 1024 <= port <= 65535)

    def _track(self, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self._links.add(task)
        task.add_done_callback(self._links.discard)
        return task

    def _dial(self, device_id: str, host: str, port: int) -> None:
        if (
            device_id == self.device_id
            or device_id in self._sessions
            or device_id in self._dialing
            or len(self._links) >= _MAX_CONNECTIONS
        ):
            return
        self._dialing.add(device_id)
        self._track(self._connect(device_id, host, port))

    async def _connect(self, device_id: str, host: str, port: int) -> None:
        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                reader, writer = await asyncio.open_connection(
                    host, port, local_addr=(self._lan.address, 0), limit=MAX_DISCOVERY
                )
            await self._link(reader, writer, host, (device_id, port))
        except _LINK_ERRORS:
            pass
        finally:
            self._dialing.discard(device_id)

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        addr = writer.get_extra_info("peername")
        if (
            not self._running
            or addr is None
            or not self._lan.allows(addr[0])
            or len(self._links) >= _MAX_CONNECTIONS
        ):
            writer.close()
            return
        task = self._track(self._link(reader, writer, addr[0], None))
        task.add_done_callback(lambda _: writer.close())

    async def _link(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        host: str,
        outgoing: tuple[str, int] | None,
    ) -> None:
        stream = TLSStream(self._tls, reader, writer, server=outgoing is not None)
        session = None
        try:
            enable_keepalive(writer.get_extra_info("socket"))
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                target = await self._negotiate(reader, writer, outgoing)
                cert = await stream.handshake()
                self._authenticate(target, cert)
                await stream.send(
                    self._identity_packet(
                        deviceName=self._name,
                        deviceType="desktop",
                        incomingCapabilities=sorted(self._incoming),
                        outgoingCapabilities=sorted(self._outgoing),
                    )
                )
                peer = PeerIdentity.read(await stream.packet())
                if peer.device_id != target:
                    raise ProtocolError("Secure identity and certificate differ")
            paired = self._authenticate(target, cert)
            if target in self._accepting:
                return
            preferred = (self.device_id < target) == (outgoing is not None)
            candidate = Session(peer, cert, host, stream, preferred, paired)
            previous = self._sessions.get(target)
            if previous is not None:
                if (
                    previous.preferred
                    or not preferred
                    or previous.pending is not None
                    or previous.certificate.fingerprint != cert.fingerprint
                ):
                    return
                previous.stream.writer.close()
            session = candidate
            self._sessions[target] = session
            if outgoing is not None:
                # Only retain an endpoint after authenticating its owner.
                if paired:
                    self._paired_endpoints[target] = (host, outgoing[1])
                session.advertised_port = outgoing[1]
            self._publish(session)
            session.callback_worker = asyncio.create_task(self._dispatch(session))
            await self._read_packets(session)
        except _LINK_ERRORS:
            pass
        finally:
            if session is not None:
                await self._end_session(session)
            await stream.close()

    async def _negotiate(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        outgoing: tuple[str, int] | None,
    ) -> str:
        if outgoing is not None:
            target = outgoing[0]
            writer.write(
                self._identity_packet(
                    targetDeviceId=target, targetProtocolVersion=PROTOCOL_VERSION
                ).encode()
            )
            await writer.drain()
            return target
        frame = await reader.readline()
        if len(frame) > MAX_DISCOVERY:
            raise ProtocolError("Cleartext identity exceeded the limit")
        packet = Packet.decode(frame)
        target = identity_id(packet)
        if (
            target == self.device_id
            or packet.body.get("targetDeviceId") != self.device_id
            or packet.body.get("targetProtocolVersion") != PROTOCOL_VERSION
            or type(packet.body.get("targetProtocolVersion")) is not int
        ):
            raise ProtocolError(
                "Cleartext identity targeted a different device or protocol"
            )
        return target

    def _authenticate(self, target: str, certificate: DeviceCertificate) -> bool:
        if certificate.device_id != target:
            raise ProtocolError("Certificate does not identify this peer")
        pin = self._pins.fingerprint(target)
        if pin is None:
            return False
        if pin != certificate.fingerprint:
            raise ProtocolError("The paired certificate changed")
        return True

    async def _end_session(self, session: Session) -> None:
        session.clear_pending()
        if session.payload_writer is not None:
            session.payload_writer.close()
        if session.callback_worker is not None:
            session.callback_worker.cancel()
            await asyncio.gather(session.callback_worker, return_exceptions=True)
        target = session.peer.device_id
        if self._sessions.get(target) is session:
            del self._sessions[target]
            self._publish(session, connected=False)

    def _snapshot(self, session: Session, *, connected: bool = True) -> Device:
        peer = session.peer
        pending = session.pending
        return Device(
            peer.device_id,
            peer.name,
            peer.device_type,
            connected,
            session.paired,
            pending.direction if pending else None,
            verification_code(
                self._identity.device, session.certificate, pending.timestamp
            )
            if pending
            else None,
            self._outgoing & peer.incoming,
            self._incoming & peer.outgoing,
        )

    def _publish(self, session: Session, *, connected: bool = True) -> None:
        device = self._snapshot(session, connected=connected)
        if connected or session.paired:
            self._records[device.device_id] = device
        else:
            self._records.pop(device.device_id, None)
        self._notify(device)

    def _notify(self, device: Device) -> None:
        if self._on_device is not None:
            try:
                self._on_device(device)
            except Exception:
                logging.getLogger(__name__).warning("Companion device callback failed")

    async def _read_packets(self, session: Session) -> None:
        while True:
            packet = await session.stream.packet()
            if self._sessions.get(session.peer.device_id) is not session:
                return
            if packet.type == PAIR:
                await self._receive_pair(session, packet)
            elif (
                session.paired
                and packet.type in self._incoming
                and packet.type in session.peer.outgoing
            ):
                try:
                    session.packets.put_nowait(packet)
                except asyncio.QueueFull as exc:
                    raise ProtocolError("Companion packet queue is full") from exc

    async def _dispatch(self, session: Session) -> None:
        while True:
            packet = await session.packets.get()
            if (
                not session.paired
                or self._sessions.get(session.peer.device_id) is not session
                or self._on_packet is None
            ):
                continue
            session.dispatching = packet
            session.claimed_payload = False
            try:
                result = self._on_packet(self._snapshot(session), packet)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logging.getLogger(__name__).warning("Companion packet callback failed")
            finally:
                session.dispatching = None

    def _session(self, device_id: str) -> Session:
        session = self._sessions.get(device_id)
        if session is None or session.stream.writer.is_closing():
            raise ProtocolError("Companion device is disconnected")
        return session

    async def _send(self, session: Session, packet: Packet) -> None:
        if self._session(session.peer.device_id) is not session:
            raise ProtocolError("Companion device reconnected")
        try:
            await session.stream.send(packet)
        except OSError:
            session.stream.writer.close()
            raise
        except (EOFError, SSL.Error) as exc:
            session.stream.writer.close()
            raise ConnectionError("Companion connection closed") from exc

    async def send(self, device_id: str, packet: Packet) -> None:
        """Send a negotiated application packet to a paired device."""
        session = self._session(device_id)
        if not session.paired:
            raise ProtocolError("Companion device is not paired")
        if (
            packet.type not in self._outgoing
            or packet.type not in session.peer.incoming
        ):
            raise ProtocolError("Companion packet type was not negotiated")
        await self._send(session, packet)

    async def receive_payload(
        self,
        device_id: str,
        packet: Packet,
        sink: Callable[[bytes], Awaitable[None] | None],
    ) -> int:
        """Stream the dispatched packet's payload after verifying its peer pin."""
        session = self._session(device_id)
        if (
            not session.paired
            or session.dispatching is not packet
            or session.claimed_payload
            or packet.payload_size is None
            or packet.payload_transfer_info is None
        ):
            raise ProtocolError("No authenticated Companion payload for this packet")
        port = packet.payload_transfer_info.get("port")
        if type(port) is not int or not self._valid_port(port, PAYLOAD_PORTS):
            raise ProtocolError("Invalid Companion payload port")
        session.claimed_payload = True
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            reader, writer = await asyncio.open_connection(
                session.host, port, local_addr=(self._lan.address, 0)
            )
        stream = TLSStream(self._tls, reader, writer, server=False)
        session.payload_writer = writer
        try:
            self._check_payload_session(session)
            certificate = await stream.handshake()
            self._check_payload_session(session)
            if not self._authenticate(device_id, certificate):
                raise ProtocolError("Payload peer is not pinned")
            remaining = packet.payload_size
            while remaining:
                async with asyncio.timeout(IO_TIMEOUT):
                    chunk = await stream.read(min(CHUNK, remaining))
                self._check_payload_session(session)
                result = sink(chunk)
                if inspect.isawaitable(result):
                    await result
                remaining -= len(chunk)
            self._check_payload_session(session)
            return packet.payload_size
        except (EOFError, SSL.Error) as exc:
            raise ConnectionError("Companion payload ended before completion") from exc
        finally:
            session.payload_writer = None
            await stream.close()

    def _check_payload_session(self, session: Session) -> None:
        if not session.paired or self._session(session.peer.device_id) is not session:
            raise ProtocolError("Companion pairing ended during transfer")

    def _pending(
        self, session: Session, direction: PairingDirection, timestamp: int
    ) -> None:
        session.clear_pending()
        expiry = asyncio.get_running_loop().call_later(
            _PAIR_TIMEOUT, self._expire, session
        )
        session.pending = PairingRequest(direction, timestamp, expiry)
        self._publish(session)

    def _expire(self, session: Session) -> None:
        session.clear_pending()
        if self._sessions.get(session.peer.device_id) is session:
            self._publish(session)

    def _remember(self, session: Session, *, notify: bool = True) -> None:
        self._pins.remember(
            session.certificate, session.peer.name, session.peer.device_type
        )
        session.clear_pending()
        session.paired = True
        if session.advertised_port is not None:
            self._paired_endpoints[session.peer.device_id] = (
                session.host,
                session.advertised_port,
            )
        if notify:
            self._publish(session)

    def _forget(self, session: Session) -> None:
        self._pins.forget(session.peer.device_id)
        self._paired_endpoints.pop(session.peer.device_id, None)
        session.clear_pending()
        session.paired = False
        if session.payload_writer is not None:
            session.payload_writer.close()
        while not session.packets.empty():
            session.packets.get_nowait()
        self._publish(session)

    async def _receive_pair(self, session: Session, packet: Packet) -> None:
        pairing = packet.body.get("pair")
        if type(pairing) is not bool or packet.payload_size is not None:
            raise ProtocolError("Invalid pairing packet")
        if not pairing:
            self._forget(session)
            return
        if session.paired:
            return
        timestamp = packet.body.get("timestamp")
        if timestamp is None:
            if session.pending is not None and session.pending.direction == "outbound":
                self._remember(session)
            return
        if type(timestamp) is not int or abs(time() - timestamp) > _CLOCK_SKEW:
            return
        if session.pending is not None:
            if (
                session.pending.direction == "inbound"
                or self.device_id < session.peer.device_id
            ):
                return
        self._pending(session, "inbound", timestamp)

    async def request_pair(self, device_id: str) -> None:
        session = self._session(device_id)
        if session.paired or session.pending is not None:
            raise ProtocolError("Companion pairing is already active")
        timestamp = int(time())
        self._pending(session, "outbound", timestamp)
        try:
            await self._send(
                session, Packet(PAIR, {"pair": True, "timestamp": timestamp})
            )
        except BaseException:
            self._expire(session)
            raise

    async def accept_pair(self, device_id: str) -> None:
        session = self._session(device_id)
        if session.pending is None or session.pending.direction != "inbound":
            raise ProtocolError("No incoming Companion pairing request")
        self._remember(session, notify=False)
        self._accepting.add(device_id)
        try:
            await self._send(session, Packet(PAIR, {"pair": True}))
        except BaseException:
            session.stream.writer.close()
            current = self._sessions.get(device_id)
            if current is session:
                self._forget(session)
            elif current is None:
                self._pins.forget(device_id)
                self._paired_endpoints.pop(device_id, None)
                session.paired = False
                self._publish(session, connected=False)
            raise
        else:
            if self._sessions.get(device_id) is session:
                self._publish(session)
        finally:
            self._accepting.discard(device_id)

    async def reject_pair(self, device_id: str) -> None:
        session = self._session(device_id)
        if session.pending is None:
            raise ProtocolError("No pending Companion pairing request")
        self._expire(session)
        await self._send(session, Packet(PAIR, {"pair": False}))

    async def unpair(self, device_id: str) -> None:
        session = self._sessions.get(device_id)
        if session is None:
            self._pins.forget(device_id)
            self._paired_endpoints.pop(device_id, None)
            if device_id in self._records:
                record = self._records.pop(device_id)
                self._notify(replace(record, paired=False))
            return
        self._forget(session)
        await self._send(session, Packet(PAIR, {"pair": False}))
