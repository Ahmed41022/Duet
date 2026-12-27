"""Loopback integration tests with an independent stdlib TLS phone simulator."""

import asyncio
import hashlib
import json
import socket
import ssl
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from time import time

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from duet.companion import Companion, Packet, ProtocolError

_HOST = "127.0.0.1"
_PHONE = "0123456789abcdef0123456789abcdef"
_IDENTITY = "kdeconnect.identity"
_PAIR = "kdeconnect.pair"
_MESSAGE = "kdeconnect.mock.message"
_OTHER = "kdeconnect.mock.unnegotiated"


def _frame(kind, **body):
    return (json.dumps({"type": kind, "body": body}) + "\n").encode()


def _build_phone(path, device_id=_PHONE):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, device_id)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert


def _phone_context(phone_path, duet_certificate, *, server=False):
    context = ssl.SSLContext(
        ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT
    )
    context.check_hostname = False
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(
        cadata=duet_certificate.public_bytes(serialization.Encoding.PEM).decode()
    )
    context.load_cert_chain(phone_path)
    return context


class _PhoneLink:
    def __init__(self, reader, writer, context, *, server=False):
        self.reader = reader
        self.writer = writer
        self.incoming = ssl.MemoryBIO()
        self.outgoing = ssl.MemoryBIO()
        self.tls = context.wrap_bio(self.incoming, self.outgoing, server_side=server)
        self.plain = bytearray()

    async def _drive(self, operation):
        while True:
            try:
                result = operation()
            except ssl.SSLWantReadError:
                self.writer.write(self.outgoing.read())
                await self.writer.drain()
                data = await self.reader.read(65536)
                if not data:
                    raise EOFError
                self.incoming.write(data)
            else:
                self.writer.write(self.outgoing.read())
                await self.writer.drain()
                return result

    async def establish(self):
        await asyncio.wait_for(self._drive(self.tls.do_handshake), 5)

    async def take(self):
        while b"\n" not in self.plain:
            self.plain.extend(await asyncio.wait_for(self._drive(self.tls.read), 5))
        frame, _, extra = self.plain.partition(b"\n")
        self.plain = extra
        return json.loads(frame)

    async def send(self, data):
        await self._drive(lambda: self.tls.write(data))

    async def identity(self):
        await self.send(
            _frame(
                _IDENTITY,
                deviceId=_PHONE,
                protocolVersion=8,
                deviceName="Simulated phone",
                deviceType="phone",
                incomingCapabilities=[_MESSAGE],
                outgoingCapabilities=[_MESSAGE, _OTHER],
            )
        )

    async def close(self):
        self.writer.close()
        await self.writer.wait_closed()


async def _wait(predicate):
    async with asyncio.timeout(5):
        while not (result := predicate()):
            await asyncio.sleep(0.01)
        return result


def _state(app, **checks):
    return next(
        (
            dev
            for dev in app.devices
            if all(getattr(dev, key) == val for key, val in checks.items())
        ),
        None,
    )


def _desktop(tmp_path, **settings):
    return Companion(
        tmp_path / "duet",
        "Test desktop",
        bind_address=_HOST,
        discovery_port=0,
        discovery_targets=(),
        tcp_port=0,
        incoming_capabilities=(_MESSAGE,),
        outgoing_capabilities=(_MESSAGE, _OTHER),
        **settings,
    )


def _broadcast(app, port):
    listener = app._udp[0].get_extra_info("sockname")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(
            _frame(_IDENTITY, deviceId=_PHONE, protocolVersion=8, tcpPort=port),
            listener,
        )


def _desktop_cert(tmp_path):
    data = (tmp_path / "duet" / "identity.pem").read_bytes()
    return x509.load_pem_x509_certificate(data)


@asynccontextmanager
async def _listening_phone(app, phone_ctx):
    arrivals = asyncio.Queue()
    writers = set()

    async def connect(reader, writer):
        writers.add(writer)
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 5))
            assert request["type"] == _IDENTITY
            assert request["body"] == {
                "deviceId": app.device_id,
                "protocolVersion": 8,
                "targetDeviceId": _PHONE,
                "targetProtocolVersion": 8,
            }
            link = _PhoneLink(reader, writer, phone_ctx)
            await link.establish()
            await link.identity()
            assert (await link.take())["body"]["deviceName"] == "Test desktop"
        except (EOFError, OSError) as exc:
            await arrivals.put(exc)
        else:
            await arrivals.put(link)

    server = await asyncio.start_server(connect, _HOST, 0)
    try:
        yield server.sockets[0].getsockname()[1], arrivals
    finally:
        server.close()
        await server.wait_closed()
        for writer in writers:
            writer.close()
        await asyncio.gather(
            *(writer.wait_closed() for writer in writers), return_exceptions=True
        )


async def _phone_dials(
    app,
    context,
    *,
    target=_PHONE,
    negotiated_id=_PHONE,
    verify=True,
):
    reader, writer = await asyncio.open_connection(_HOST, app.tcp_port)
    writer.write(
        _frame(
            _IDENTITY,
            deviceId=negotiated_id,
            protocolVersion=8,
            targetDeviceId=app.device_id if target == _PHONE else target,
            targetProtocolVersion=8,
        )
    )
    await writer.drain()
    if not verify:
        return reader, writer
    link = _PhoneLink(reader, writer, context, server=True)
    try:
        await link.establish()
        await link.identity()
        assert (await link.take())["type"] == _IDENTITY
        return link
    except BaseException:
        await link.close()
        raise


def test_udp_discovery_pairing_capabilities_and_automatic_reconnect(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("duet.companion.service._DISCOVERY_INTERVAL", 0.1)

    async def scenario():
        received = []
        app = _desktop(tmp_path, on_packet=lambda _, packet: received.append(packet))
        phone_path = tmp_path / "phone.pem"
        phone_cert = _build_phone(phone_path)
        await app.start()
        cert = _desktop_cert(tmp_path)
        phone_context = _phone_context(phone_path, cert)
        try:
            async with _listening_phone(app, phone_context) as (port, arrivals):
                _broadcast(app, port)
                link = await asyncio.wait_for(arrivals.get(), 5)
                ready = await _wait(lambda: _state(app, connected=True, paired=False))
                assert ready.name == "Simulated phone"
                assert ready.incoming_capabilities == {_MESSAGE}
                assert ready.outgoing_capabilities == {_MESSAGE}

                await link.send(_frame(_MESSAGE, text="unpaired"))
                await link.send(_frame(_PAIR, pair=True))
                with pytest.raises(ProtocolError):
                    await app.send(_PHONE, Packet(_MESSAGE, {}))
                with pytest.raises(ProtocolError):
                    await app.accept_pair(_PHONE)
                await link.send(_frame(_PAIR, pair=True, timestamp=int(time())))
                await _wait(lambda: _state(app, pairing="inbound", paired=False))
                await app.reject_pair(_PHONE)
                assert (await link.take())["body"] == {"pair": False}
                assert received == []

                await app.request_pair(_PHONE)
                request = await link.take()
                assert request["type"] == _PAIR
                assert request["body"]["pair"] is True
                timestamp = str(request["body"]["timestamp"]).encode()
                spki = [
                    item.public_key().public_bytes(
                        serialization.Encoding.DER,
                        serialization.PublicFormat.SubjectPublicKeyInfo,
                    )
                    for item in (phone_cert, cert)
                ]
                expected = (
                    hashlib.sha256(max(spki) + min(spki) + timestamp)
                    .hexdigest()
                    .upper()[:8]
                )
                assert _state(app, pairing="outbound").verification_code == expected
                assert not _state(app, pairing="outbound").paired
                await link.send(_frame(_PAIR, pair=True))
                await _wait(lambda: _state(app, paired=True))

                await link.send(_frame(_OTHER, text="unnegotiated"))
                await link.send(_frame(_MESSAGE, text="paired"))
                await _wait(lambda: received)
                assert [packet.body["text"] for packet in received] == ["paired"]
                await app.send(_PHONE, Packet(_MESSAGE, {"text": "desktop"}))
                assert (await link.take())["body"] == {"text": "desktop"}
                with pytest.raises(ProtocolError):
                    await app.send(_PHONE, Packet(_OTHER, {}))

                await link.close()
                again = await asyncio.wait_for(arrivals.get(), 5)
                await _wait(lambda: _state(app, connected=True, paired=True))
                await again.send(_frame(_MESSAGE, text="reconnected"))
                await _wait(lambda: len(received) == 2)
                assert received[-1].body == {"text": "reconnected"}
        finally:
            await app.close()

        restarted = _desktop(tmp_path)
        await restarted.start()
        try:
            assert restarted.device_id == app.device_id
            assert _state(restarted, device_id=_PHONE, connected=False, paired=True)
            await restarted.unpair(_PHONE)
        finally:
            await restarted.close()
        await restarted.start()
        try:
            assert restarted.devices == ()
        finally:
            await restarted.close()

    asyncio.run(scenario())


def test_inbound_pair_reject_expiry_and_changed_certificate(tmp_path, monkeypatch):
    monkeypatch.setattr("duet.companion.service._PAIR_TIMEOUT", 0.3)

    async def scenario():
        app = _desktop(tmp_path)
        phone_path = tmp_path / "phone.pem"
        imposter_path = tmp_path / "imposter.pem"
        _build_phone(phone_path)
        _build_phone(imposter_path)
        await app.start()
        cert = _desktop_cert(tmp_path)
        phone_context = _phone_context(phone_path, cert, server=True)
        try:
            reader, writer = await _phone_dials(
                app, phone_context, target="x" * 32, verify=False
            )
            assert await asyncio.wait_for(reader.read(), 5) == b""
            writer.close()
            await writer.wait_closed()

            link = await _phone_dials(app, phone_context)
            try:
                await link.send(_frame(_PAIR, pair=True, timestamp=int(time())))
                await _wait(lambda: _state(app, pairing="inbound", paired=False))
                await app.reject_pair(_PHONE)
                assert (await link.take())["body"] == {"pair": False}
                await link.send(_frame(_PAIR, pair=True, timestamp=int(time())))
                await _wait(lambda: _state(app, pairing="inbound", paired=False))
                await _wait(lambda: _state(app, pairing=None, paired=False))
                with pytest.raises(ProtocolError):
                    await app.accept_pair(_PHONE)
                await link.send(_frame(_PAIR, pair=True, timestamp=int(time())))
                await _wait(lambda: _state(app, pairing="inbound", paired=False))
                await app.accept_pair(_PHONE)
                assert (await link.take())["body"] == {"pair": True}
                assert _state(app, pairing=None, paired=True)
            finally:
                await link.close()
            await _wait(lambda: _state(app, connected=False, paired=True))

            imposter_context = _phone_context(imposter_path, cert, server=True)
            with pytest.raises((EOFError, OSError)):
                await _phone_dials(app, imposter_context)
            assert _state(app, connected=False, paired=True)
            genuine = await _phone_dials(app, phone_context)
            try:
                await _wait(lambda: _state(app, connected=True, paired=True))
                await genuine.send(_frame(_PAIR, pair=False))
                await _wait(lambda: _state(app, connected=True, paired=False))
            finally:
                await genuine.close()
        finally:
            await app.close()

    asyncio.run(scenario())


def test_payload_is_bound_to_dispatched_packet_and_exact_control_certificate(tmp_path):
    async def scenario():
        transfers = asyncio.Queue()

        async def plugin(device, packet):
            data = bytearray()
            try:
                size = await app.receive_payload(device.device_id, packet, data.extend)
            except (ValueError, OSError) as exc:
                await transfers.put((exc, bytes(data)))
            else:
                await transfers.put((size, bytes(data)))

        app = _desktop(tmp_path, on_packet=plugin)
        phone_path = tmp_path / "phone.pem"
        imposter_path = tmp_path / "imposter.pem"
        _build_phone(phone_path)
        _build_phone(imposter_path)
        await app.start()
        content = b"generated test content" * 8192
        cert = _desktop_cert(tmp_path)
        phone_context = _phone_context(phone_path, cert, server=True)

        @asynccontextmanager
        async def payload_server(identity, data):
            async def transmit(_, writer):
                try:
                    writer.write(data)
                    await writer.drain()
                except OSError:
                    pass
                finally:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except OSError:
                        pass

            context = _phone_context(identity, cert, server=True)
            server = await asyncio.start_server(transmit, _HOST, 0, ssl=context)
            async with server:
                yield server.sockets[0].getsockname()[1]

        try:
            link = await _phone_dials(app, phone_context)
            try:
                await link.send(_frame(_PAIR, pair=True, timestamp=int(time())))
                await _wait(lambda: _state(app, pairing="inbound"))
                await app.accept_pair(_PHONE)
                await link.take()
                async with payload_server(phone_path, content) as port:
                    packet = Packet(_MESSAGE, {}, len(content), {"port": port})
                    with pytest.raises(ProtocolError):
                        await app.receive_payload(_PHONE, packet, lambda _: None)
                    await link.send(packet.encode())
                    assert await asyncio.wait_for(transfers.get(), 5) == (
                        len(content),
                        content,
                    )

                async with payload_server(imposter_path, content) as port:
                    await link.send(
                        Packet(_MESSAGE, {}, len(content), {"port": port}).encode()
                    )
                    error, data = await asyncio.wait_for(transfers.get(), 5)
                    assert isinstance(error, ProtocolError)
                    assert data == b""

                async with payload_server(phone_path, b"truncated") as port:
                    await link.send(
                        Packet(_MESSAGE, {}, len(content), {"port": port}).encode()
                    )
                    error, data = await asyncio.wait_for(transfers.get(), 5)
                    assert isinstance(error, ConnectionError)
                    assert data == b"truncated"
            finally:
                await link.close()
        finally:
            await app.close()

    asyncio.run(scenario())


def test_start_announces_only_minimal_identity_over_udp(tmp_path):
    async def scenario():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind((_HOST, 0))
            receiver.setblocking(False)
            app = Companion(
                tmp_path / "duet",
                "Private name",
                bind_address=_HOST,
                discovery_port=0,
                tcp_port=0,
                discovery_targets=(receiver.getsockname(),),
            )
            await app.start()
            try:
                read = asyncio.get_running_loop().sock_recvfrom(receiver, 4096)
                data, source = await asyncio.wait_for(read, 5)
                assert source[0] == _HOST
                assert json.loads(data)["body"] == {
                    "deviceId": app.device_id,
                    "protocolVersion": 8,
                    "tcpPort": app.tcp_port,
                }
            finally:
                await app.close()

    asyncio.run(scenario())


def test_failed_accept_rolls_back_pairing(tmp_path, monkeypatch):
    async def scenario():
        app = _desktop(tmp_path)
        phone_path = tmp_path / "phone.pem"
        _build_phone(phone_path)
        await app.start()
        try:
            context = _phone_context(phone_path, _desktop_cert(tmp_path), server=True)
            link = await _phone_dials(app, context)
            try:
                await link.send(_frame(_PAIR, pair=True, timestamp=int(time())))
                await _wait(lambda: _state(app, pairing="inbound"))

                async def unavailable(*_):
                    raise ConnectionError("test send failure")

                monkeypatch.setattr(app, "_send", unavailable)
                with pytest.raises(ConnectionError):
                    await app.accept_pair(_PHONE)
                assert not any(device.paired for device in app.devices)
            finally:
                await link.close()
        finally:
            await app.close()

        restarted = _desktop(tmp_path)
        await restarted.start()
        try:
            assert restarted.devices == ()
        finally:
            await restarted.close()

    asyncio.run(scenario())
