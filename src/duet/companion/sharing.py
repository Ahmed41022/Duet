"""Companion clipboard and inbound sharing using Duet's Received folder."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import AsyncIterator, Callable
from threading import Lock
from typing import TYPE_CHECKING

from duet.core.uploads import UploadError, UploadStore

if TYPE_CHECKING:
    from duet.companion import Device, Packet
    from duet.companion_desktop import CompanionFeature, DesktopCompanion

CLIPBOARD = "kdeconnect.clipboard"
CLIPBOARD_CONNECT = "kdeconnect.clipboard.connect"
SHARE_REQUEST = "kdeconnect.share.request"
SHARE_UPDATE = "kdeconnect.share.request.update"
# JSON escaping can expand a byte to six characters on the wire.
_MAX_TEXT_BYTES = 32 * 1024


def _text_bytes(value: object) -> bytes | None:
    if not isinstance(value, str) or len(value) > _MAX_TEXT_BYTES:
        return None
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return data if len(data) <= _MAX_TEXT_BYTES else None


class _PayloadChunks:
    """Adapt the companion byte stream to the verified Stage 1 chunk API."""

    def __init__(self, store: UploadStore, device_id: str, upload_id: str, size: int):
        self.store = store
        self.device_id = device_id
        self.upload_id = upload_id
        self.remaining = size
        self.index = 0
        self.pending = bytearray()

    async def write(self, data: bytes) -> None:
        if len(data) > self.remaining:
            raise ValueError("The share exceeded its declared size")
        self.remaining -= len(data)
        for offset in range(0, len(data), self.store.chunk_size):
            block = memoryview(data)[offset : offset + self.store.chunk_size]
            room = self.store.chunk_size - len(self.pending)
            self.pending.extend(block[:room])
            if len(self.pending) == self.store.chunk_size:
                await self._flush()
            self.pending.extend(block[room:])

    async def finish(self) -> dict[str, str | int]:
        if self.remaining:
            raise ValueError("The share ended before its declared size")
        if self.pending:
            await self._flush()
        return await self.store.complete(self.device_id, self.upload_id)

    async def _flush(self) -> None:
        data = self.pending

        async def body() -> AsyncIterator[bytes]:
            yield data

        await self.store.put_chunk(
            self.device_id,
            self.upload_id,
            self.index,
            hashlib.sha256(data).hexdigest(),
            body(),
            len(data),
        )
        self.index += 1
        self.pending = bytearray()


class Sharing:
    """Event-loop handlers shared by two independently enabled features."""

    def __init__(self) -> None:
        self.deliver_clipboard: Callable[[str, str, object], None] | None = None
        self._clipboard_lock = Lock()
        self._clipboard_sessions: dict[str, object] = {}
        self._clipboard_changed_at = 0
        self._transfers: dict[str, set[asyncio.Task]] = {}

    def receive_clipboard(
        self, controller: DesktopCompanion, device: Device, packet: Packet
    ) -> None:
        if not (device.paired and device.connected) or packet.payload_size is not None:
            return
        text = packet.body.get("content")
        deliver = self.deliver_clipboard
        if deliver is None or not isinstance(text, str) or _text_bytes(text) is None:
            return
        now = time.time_ns() // 1_000_000
        if packet.type == CLIPBOARD_CONNECT:
            timestamp = packet.body.get("timestamp")
            if type(timestamp) is not int or timestamp <= self._clipboard_changed_at:
                return
        elif packet.type != CLIPBOARD:
            return
        self._clipboard_changed_at = now
        with self._clipboard_lock:
            session = self._clipboard_sessions.setdefault(device.device_id, object())
        deliver(device.device_id, text, session)

    def apply_clipboard(
        self, device_id: str, session: object, apply: Callable[[], None]
    ) -> None:
        """Apply a queued GUI event only while its device is still enabled."""
        with self._clipboard_lock:
            if self._clipboard_sessions.get(device_id) is session:
                apply()

    def disable_clipboard(self, controller: DesktopCompanion, device_id: str) -> None:
        with self._clipboard_lock:
            self._clipboard_sessions.pop(device_id, None)

    def clipboard_device(self, controller: DesktopCompanion, device: Device) -> None:
        if not device.connected:
            self.disable_clipboard(controller, device.device_id)

    async def clipboard_action(
        self, controller: DesktopCompanion, device: Device, action: str, data: object
    ) -> None:
        from duet.companion import Packet

        if (
            action != "copy"
            or not (device.paired and device.connected)
            or CLIPBOARD not in device.incoming_capabilities
            or _text_bytes(data) is None
        ):
            return
        self._clipboard_changed_at = time.time_ns() // 1_000_000
        await controller.send(device.device_id, Packet(CLIPBOARD, {"content": data}))

    async def receive_share(
        self, controller: DesktopCompanion, device: Device, packet: Packet
    ) -> None:
        if not (device.connected and device.paired) or packet.type != SHARE_REQUEST:
            return

        file_name = packet.body.get("filename")
        if "filename" in packet.body:
            if (
                not isinstance(file_name, str)
                or not file_name.strip()
                or packet.payload_size is None
                or packet.payload_transfer_info is None
            ):
                return
            inline = None
            size = packet.payload_size
        else:
            if (
                packet.payload_size is not None
                or packet.payload_transfer_info is not None
            ):
                return
            key = "url" if "url" in packet.body else "text"
            inline = _text_bytes(packet.body.get(key))
            if inline is None:
                return
            file_name = "Shared link.txt" if key == "url" else "Shared text.txt"
            size = len(inline)

        tasks = self._transfers.setdefault(device.device_id, set())
        if len(tasks) >= controller.config.max_parallel_uploads:
            return
        task = asyncio.create_task(
            self._save_share(
                controller, device.device_id, file_name, size, packet, inline
            )
        )
        tasks.add(task)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
        finally:
            tasks.discard(task)
            if not tasks:
                self._transfers.pop(device.device_id, None)

    async def cancel_shares(self, controller: DesktopCompanion, device_id: str) -> None:
        tasks = tuple(self._transfers.get(device_id, ()))
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _save_share(
        self,
        controller: DesktopCompanion,
        device_id: str,
        name: str,
        size: int,
        packet: Packet,
        inline: bytes | None,
    ) -> None:
        store = UploadStore(
            controller.received_directory,
            observer=controller.transfer_observer,
            max_file_size=controller.config.max_file_size,
        )
        upload_id = None
        try:
            creation = asyncio.create_task(
                store.create(device_id, name=name, size=size)
            )
            try:
                created = await asyncio.shield(creation)
            except asyncio.CancelledError:
                created = await creation
                upload_id = created["upload_id"]
                raise
            upload_id = created["upload_id"]
            chunks = _PayloadChunks(store, device_id, upload_id, size)
            if inline is None:
                await controller.receive_payload(device_id, packet, chunks.write)
            else:
                await chunks.write(inline)
            await chunks.finish()
            upload_id = None
        finally:
            try:
                if upload_id is not None:
                    try:
                        await store.discard(device_id, upload_id)
                    except UploadError:
                        # Completion may have published the file before cancellation.
                        pass
            finally:
                await store.close()


def features() -> tuple[CompanionFeature, ...]:
    """Build fresh feature handlers and their GUI bridge for one desktop runtime."""
    from duet.companion_desktop import CompanionFeature

    sharing = Sharing()
    return (
        CompanionFeature(
            "clipboard",
            "Clipboard sync",
            incoming=(CLIPBOARD, CLIPBOARD_CONNECT),
            outgoing=(CLIPBOARD,),
            on_packet=sharing.receive_clipboard,
            on_action=sharing.clipboard_action,
            on_device=sharing.clipboard_device,
            on_disable=sharing.disable_clipboard,
            adapter=sharing,
        ),
        CompanionFeature(
            "share",
            "Receive shares",
            incoming=(SHARE_REQUEST, SHARE_UPDATE),
            on_packet=sharing.receive_share,
            on_disable=sharing.cancel_shares,
        ),
    )
