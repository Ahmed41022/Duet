"""Asyncio streams and OpenSSL memory BIOs for reversed-role mutual TLS."""

import asyncio

from OpenSSL import SSL

from .certificates import DeviceCertificate, LocalIdentity, read_certificate
from .packets import MAX_PACKET, Packet, ProtocolError

HANDSHAKE_TIMEOUT = 8
IO_TIMEOUT = 30
CHUNK = 64 * 1024


def tls_context(identity: LocalIdentity) -> SSL.Context:
    context = SSL.Context(SSL.TLS_METHOD)
    context.set_min_proto_version(SSL.TLS1_2_VERSION)
    context.set_options(SSL.OP_NO_TICKET | SSL.OP_NO_RENEGOTIATION)
    context.set_session_cache_mode(SSL.SESS_CACHE_OFF)
    context.use_certificate(identity.device.certificate)
    context.use_privatekey(identity.key)
    # Every peer presents a self-issued identity here. The verified TLS proof of
    # possession and the certificate pin check gate application data separately.
    context.set_verify(
        SSL.VERIFY_PEER | SSL.VERIFY_FAIL_IF_NO_PEER_CERT, _verify_certificate
    )
    return context


def _verify_certificate(_connection, _certificate, _error, depth, _verified) -> bool:
    return depth == 0


class TLSStream:
    def __init__(
        self,
        context: SSL.Context,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        server: bool,
    ) -> None:
        self._connection = SSL.Connection(context)
        if server:
            self._connection.set_accept_state()
        else:
            self._connection.set_connect_state()
        self._reader = reader
        self.writer = writer
        self._plain = bytearray()
        self._write_lock = asyncio.Lock()

    async def handshake(self) -> DeviceCertificate:
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            while True:
                try:
                    self._connection.do_handshake()
                except SSL.WantReadError:
                    await self._flush()
                    await self._feed()
                else:
                    await self._flush()
                    break
        cert = self._connection.get_peer_certificate(as_cryptography=True)
        if cert is None:
            raise ProtocolError("Peer omitted its TLS certificate")
        return read_certificate(cert)

    async def _flush(self) -> None:
        while True:
            try:
                data = self._connection.bio_read(CHUNK)
            except SSL.WantReadError:
                break
            self.writer.write(data)
        await self.writer.drain()

    async def _feed(self) -> None:
        data = await self._reader.read(CHUNK)
        if not data:
            raise EOFError
        self._connection.bio_write(data)

    async def _read(self, size: int) -> bytes:
        while True:
            try:
                return self._connection.recv(size)
            except SSL.WantReadError:
                await self._flush()
                await self._feed()
            except SSL.ZeroReturnError as exc:
                raise EOFError from exc

    async def read(self, size: int) -> bytes:
        if self._plain:
            result = bytes(self._plain[:size])
            del self._plain[:size]
            return result
        return await self._read(size)

    async def packet(self) -> Packet:
        while True:
            end = self._plain.find(b"\n")
            if end != -1:
                frame = bytes(self._plain[: end + 1])
                del self._plain[: end + 1]
                return Packet.decode(frame)
            if len(self._plain) >= MAX_PACKET:
                raise ProtocolError("Control packet exceeds the framing limit")
            self._plain.extend(await self._read(CHUNK))

    async def send(self, packet: Packet) -> None:
        async with asyncio.timeout(IO_TIMEOUT), self._write_lock:
            frame = packet.encode()
            offset = 0
            while offset < len(frame):
                offset += self._connection.send(frame[offset:])
                await self._flush()

    async def close(self) -> None:
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except OSError:
            pass
