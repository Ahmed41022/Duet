"""The desktop's Qt-independent bridge to the LAN server and local state."""

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from aiohttp import web

from duet.companion_desktop import CompanionFeature, DesktopCompanion
from duet.companion_features import default_features
from duet.core._idle import IdleTracker
from duet.core._network import (
    NetworkInterface,
    is_address_assigned,
    is_private_ipv4,
    list_network_interfaces,
    select_network,
)
from duet.core.config import Config
from duet.core.device_status import DeviceStatus
from duet.core.history import HistoryStore, TransferObserver
from duet.core.outbox import Outbox, default_database
from duet.core.pairing import PairingManager, PairingOffer, Session
from duet.core.tls import TLSIdentity, prepare_tls, sharing_url
from duet.server.app import create_app
from duet.server.lifecycle import StopReason, install_lifecycle
from duet.server.text import TEXT


class DesktopRuntime:
    """Own an asyncio worker and expose cached snapshots to the UI thread."""

    def __init__(
        self,
        *,
        config: Config | None = None,
        data_directory: Path | None = None,
        port: int = 8765,
        offer_ttl: float = 600,
        companion_features: tuple[CompanionFeature, ...] | None = None,
        companion_factory: Callable | None = None,
    ) -> None:
        if not 1 <= port <= 65535:
            raise ValueError("Port must be between 1 and 65535")
        if not 0 < offer_ttl < float("inf"):
            raise ValueError("Pairing lifetime must be finite and positive")
        data = (
            Path(data_directory)
            if data_directory is not None
            else default_database().parent
        )
        self._settings_path = data / "desktop.json"
        self._tls_directory = data / "tls"
        self._outbox = Outbox(data / "outbox.sqlite3")
        self._history = HistoryStore(data / "history.sqlite3")
        self._config = config or Config()
        self._companion_observer = TransferObserver(
            self._history, on_receive=self._received_file
        )
        self._companion = DesktopCompanion(
            data / "companion",
            self._config,
            default_features() if companion_features is None else companion_features,
            self._companion_observer,
            companion_factory,
        )
        self._port = port
        self._offer_ttl = offer_ttl
        self._bind: str | None = None
        self._https = False
        self._tls_identity: TLSIdentity | None = None
        self._networks: tuple[NetworkInterface, ...] = ()
        self._network: NetworkInterface | None = None
        self._idle: IdleTracker | None = None
        self._stop_reason: str | None = None
        self._runner: web.AppRunner | None = None
        self._app: web.Application | None = None
        self._url: str | None = None
        self._pairing: PairingManager | None = None
        self._pairing_offer: PairingOffer | None = None
        self._observer: TransferObserver | None = None
        self._device_status: DeviceStatus | None = None
        self._devices: dict[str, dict] = {}
        self._outbox_rows: list[dict] = []
        self._history_rows: list[dict] = []
        self._history_query = ""
        self._displayed_history_query = ""
        self._error: str | None = None
        self._refresh_error: str | None = None
        self._closed = False
        self._submission_lock = threading.Lock()
        self._snapshot_lock = threading.Lock()
        self._received_lock = threading.Lock()
        self._received: list[str] = []
        self._snapshot: dict = {}
        self._publish()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run, name="Duet desktop server", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._commands = asyncio.Lock()
        self._storage_lock = asyncio.Lock()
        self._companion_commands = asyncio.Lock()
        self._initialized = self._loop.create_task(self._load_settings())
        self._refresh = self._loop.create_task(self._refresh_storage())
        self._companion_monitor = self._loop.create_task(self._monitor_companion())
        self._tick = self._loop.create_task(self._publish_periodically())
        try:
            self._loop.run_forever()
        finally:
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.run_until_complete(self._loop.shutdown_default_executor())
            self._loop.close()

    async def _load_settings(self) -> None:
        try:
            values = await asyncio.to_thread(self._read_settings)
            if values is not None:
                self._config, self._bind, self._https = values
                self._companion.config = self._config
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self._error = f"Could not load desktop settings: {exc}"
        self._publish()

    def _read_settings(self) -> tuple[Config, str | None, bool] | None:
        try:
            values = json.loads(self._settings_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        return self._settings(
            values["received_directory"],
            values["idle_timeout_seconds"],
            values["bind"],
            values.get("https", False),
        )

    def _settings(
        self,
        received_directory: Path | str,
        idle_timeout_seconds: int,
        bind: str | None,
        https: bool,
    ) -> tuple[Config, str | None, bool]:
        if type(https) is not bool:
            raise ValueError("HTTPS must be enabled or disabled")
        if not str(received_directory).strip():
            raise ValueError("Select a Received folder")
        if bind is not None and (
            not isinstance(bind, str) or not is_private_ipv4(bind)
        ):
            raise ValueError("Bind address must be a private RFC 1918 IPv4 address")
        config = replace(
            self._config,
            received_directory=Path(received_directory).expanduser().absolute(),
            idle_timeout_seconds=idle_timeout_seconds,
        )
        return config, bind, https

    def _save_settings(self, config: Config, bind: str | None, https: bool) -> None:
        values = {
            "received_directory": str(config.received_directory),
            "idle_timeout_seconds": config.idle_timeout_seconds,
            "bind": bind,
            "https": https,
        }
        parent = self._settings_path.parent
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with NamedTemporaryFile(dir=parent, delete=False) as temporary:
            path = Path(temporary.name)
        try:
            path.write_text(json.dumps(values, indent=2) + "\n", encoding="utf-8")
            path.replace(self._settings_path)
        finally:
            path.unlink(missing_ok=True)

    def snapshot(self) -> dict:
        """Return an independent copy without querying the worker or disk."""
        with self._snapshot_lock:
            snapshot = self._snapshot
        return deepcopy(snapshot)

    def _publish(self) -> None:
        pairing = self._pairing
        if pairing is not None:
            devices = pairing.devices()
            for device in devices:
                if device.id not in self._devices:
                    self._see_device(device)
            self._devices = {device.id: self._devices[device.id] for device in devices}
        offer = self._pairing_offer
        observer = self._observer
        tls = self._tls_identity
        messages = self._app[TEXT].messages() if self._app is not None else []
        snapshot = {
            "running": self._runner is not None,
            "companion": self._companion.snapshot(self._networks),
            "url": self._url,
            "pin": offer.pin if offer else None,
            "token": offer.token if offer else None,
            "devices": [dict(device) for device in self._devices.values()],
            "transfers": (observer.active() if observer else [])
            + self._companion_observer.active(),
            "history": self._history_rows,
            "history_query": self._displayed_history_query,
            "outbox": self._outbox_rows,
            "messages": [
                {
                    "id": message["id"],
                    "text": message["text"],
                    "direction": "outgoing"
                    if message["source"] == "pc"
                    else "incoming",
                    "created_at": message["created_at"],
                }
                for message in messages
            ],
            "received_directory": str(self._config.received_directory),
            "idle_timeout_seconds": self._config.idle_timeout_seconds,
            "bind": self._bind,
            "https": self._https,
            "tls_fingerprint": tls.fingerprint if tls else None,
            "tls_certificate_path": str(tls.root_certificate) if tls else None,
            "error": self._error
            or self._refresh_error
            or (observer and observer.error)
            or self._companion_observer.error,
            "network_name": self._network.name if self._network else None,
            "network_is_public": self._network.profile == "public"
            if self._network
            else None,
            "network_warning": self._network.warning if self._network else None,
            "stop_reason": self._stop_reason,
            "network_addresses": [
                {"name": network.name, "address": network.address}
                for network in self._networks
            ],
        }
        with self._snapshot_lock:
            self._snapshot = snapshot

    async def _publish_periodically(self) -> None:
        while True:
            offer = self._pairing_offer
            if offer is not None and time.monotonic() >= offer.expires_at:
                self._rotate_offer()
            self._publish()
            await asyncio.sleep(0.15)

    async def _discover_networks(self) -> None:
        try:
            self._networks = await asyncio.to_thread(list_network_interfaces)
        except OSError:
            self._networks = ()
        self._publish()

    async def _monitor_companion(self) -> None:
        next_refresh = 0.0
        while True:
            now = time.monotonic()
            if now >= next_refresh:
                await self._discover_networks()
                next_refresh = time.monotonic() + 6
            if self._companion.address:
                async with self._companion_commands:
                    try:
                        await self._companion.check_address(self._networks)
                    except OSError:
                        await self._companion.stop()
                        self._companion.error = (
                            "Could not verify the selected private network."
                        )
                    self._publish()
            await asyncio.sleep(1)

    async def _companion_command(self, action, args) -> None:
        await asyncio.shield(self._initialized)
        async with self._companion_commands:
            self._companion.error = None
            try:
                await action(*args)
            except (OSError, ValueError, RuntimeError) as exc:
                self._companion.error = str(exc) or "Companion operation failed."
            finally:
                self._publish()

    def _submit_companion(self, action, *args) -> Future:
        with self._submission_lock:
            if self._closed:
                raise RuntimeError("The desktop runtime has closed")
            return asyncio.run_coroutine_threadsafe(
                self._companion_command(action, args), self._loop
            )

    def companion_start(self, bind: str | None = None) -> Future:
        return self._submit_companion(self._start_companion, bind)

    async def _start_companion(self, bind: str | None) -> None:
        await self._discover_networks()
        if bind is None and not self._companion.snapshot(self._networks)["networks"]:
            raise ValueError(
                "Connect to a trusted private network before starting discovery."
            )
        await self._companion.start(bind, self._networks)

    def companion_stop(self) -> Future:
        return self._submit_companion(self._companion.stop)

    def companion_refresh(self) -> Future:
        return self._submit_companion(self._refresh_companion)

    async def _refresh_companion(self) -> None:
        await self._discover_networks()
        await self._companion.check_address(self._networks)
        if self._companion.address:
            await self._companion.discover()

    def companion_request_pair(self, device_id: str) -> Future:
        return self._submit_companion(self._companion.request_pair, device_id)

    def companion_accept_pair(self, device_id: str) -> Future:
        return self._submit_companion(self._companion.accept_pair, device_id)

    def companion_reject_pair(self, device_id: str) -> Future:
        return self._submit_companion(self._companion.reject_pair, device_id)

    def companion_unpair(self, device_id: str) -> Future:
        return self._submit_companion(self._companion.unpair, device_id)

    def companion_set_feature(self, device_id: str, key: str, enabled: bool) -> Future:
        return self._submit_companion(
            self._companion.set_feature, device_id, key, enabled
        )

    def companion_send(self, device_id: str, key: str, packet) -> Future:
        return self._submit_companion(
            self._companion.send_feature, device_id, key, packet
        )

    def companion_action(
        self, device_id: str, key: str, action: str, data=None
    ) -> Future:
        return self._submit_companion(
            self._companion.action, device_id, key, action, data
        )

    def companion_feature(self, key: str) -> CompanionFeature | None:
        return self._companion.feature(key)

    async def _refresh_storage(self) -> None:
        while True:
            await self._read_storage()
            self._publish()
            await asyncio.sleep(0.5)

    async def _read_storage(self) -> None:
        async with self._storage_lock:
            query = self._history_query
            try:
                offers, history = await asyncio.to_thread(self._storage_rows, query)
            except (OSError, sqlite3.Error):
                self._refresh_error = "Could not read the outbox or transfer history"
            else:
                self._outbox_rows = offers
                self._history_rows = history
                self._displayed_history_query = query
                self._refresh_error = None

    def _storage_rows(self, query: str) -> tuple[list[dict], list[dict]]:
        offers = self._outbox.list() if self._outbox.database.exists() else []
        history = (
            self._history.list(query=query) if self._history.database.exists() else []
        )
        return [offer.public() for offer in offers], history

    def search_history(self, query: str) -> Future:
        return self._submit(self._search_history, query)

    async def _search_history(self, query: str) -> None:
        self._history_query = query
        await self._read_storage()

    def _received_file(self, name: str) -> None:
        with self._received_lock:
            self._received.append(name)

    def take_received(self) -> list[str]:
        """Drain completed receives recorded by this runtime since the last poll."""
        with self._received_lock:
            received, self._received = self._received, []
        return received

    def _see_device(self, session: Session) -> None:
        now = datetime.now(UTC).isoformat()
        device = self._devices.setdefault(
            session.id,
            {
                "id": session.id,
                "name": session.address,
                "connected_at": now,
            },
        )
        device["last_seen"] = now

    def _rotate_offer(self) -> None:
        if self._pairing is not None:
            self._pairing_offer = self._pairing.issue_offer()
            self._publish()

    async def _command(self, action: Callable[..., Coroutine], args: tuple) -> None:
        await asyncio.shield(self._initialized)
        async with self._commands:
            try:
                await action(*args)
            except (OSError, ValueError, sqlite3.Error) as exc:
                self._error = str(exc)
            else:
                self._error = None
            finally:
                self._publish()

    def _submit(self, action: Callable[..., Coroutine], *args: object) -> Future:
        with self._submission_lock:
            if self._closed:
                raise RuntimeError("The desktop runtime has closed")
            return asyncio.run_coroutine_threadsafe(
                self._command(action, args), self._loop
            )

    def start(self) -> Future:
        return self._submit(self._start)

    async def _start(self) -> None:
        if self._runner is not None:
            return
        self._networks = await asyncio.to_thread(list_network_interfaces)
        network = select_network(self._bind, candidates=self._networks)
        host = network.address
        https = self._https
        identity = None
        if https:
            identity = await asyncio.to_thread(
                prepare_tls, host, directory=self._tls_directory
            )
        pairing = PairingManager(offer_ttl=self._offer_ttl)
        observer = TransferObserver(self._history, on_receive=self._received_file)
        device_status = DeviceStatus(self._outbox.database.with_name("devices"))
        app = create_app(
            pairing,
            host=host,
            port=self._port,
            https=https,
            config=self._config,
            on_paired=self._rotate_offer,
            outbox=self._outbox,
            observer=observer,
            device_status=device_status,
            on_device_seen=self._see_device,
        )

        def stop(reason: StopReason) -> None:
            self._loop.create_task(self._automatic_stop(app, reason))

        tracker = install_lifecycle(
            app,
            host,
            self._config.idle_timeout_seconds,
            stop,
            address_is_assigned=is_address_assigned,
        )
        runner = web.AppRunner(
            app, access_log=None, handler_cancellation=True, shutdown_timeout=1
        )
        try:
            await runner.setup()
            await web.TCPSite(
                runner,
                host=host,
                port=self._port,
                ssl_context=identity.context if identity else None,
            ).start()
        except BaseException:
            await runner.cleanup()
            raise
        self._app, self._runner = app, runner
        self._idle, self._network, self._stop_reason = tracker, network, None
        self._url = sharing_url(host, self._port, https=https)
        self._tls_identity = identity
        self._pairing, self._observer = pairing, observer
        self._device_status = device_status
        self._rotate_offer()

    async def _automatic_stop(self, app: web.Application, reason: StopReason) -> None:
        async with self._commands:
            if self._app is app:
                await self._stop(
                    "Stopped after inactivity"
                    if reason == "idle"
                    else "Network address changed. Start sharing to pair again."
                )
                self._publish()

    def stop(self) -> Future:
        return self._submit(self._stop)

    async def _stop(self, reason: str | None = None) -> None:
        if self._runner is None:
            return
        try:
            await self._runner.cleanup()
        finally:
            self._app = self._runner = self._pairing = self._pairing_offer = None
            self._url = None
            self._tls_identity = None
            self._stop_reason = reason
            self._idle = self._network = None
            self._observer = None
            self._device_status = None
            self._devices.clear()
        await self._read_storage()

    def revoke(self, id: str) -> Future:
        return self._submit(self._revoke, id)

    async def _revoke(self, id: str) -> None:
        if self._pairing is not None and self._pairing.revoke(id):
            if self._device_status is not None:
                self._device_status.changed()

    def offer(self, path: Path | str) -> Future:
        return self._submit(self._offer, path)

    async def _offer(self, path: Path | str) -> None:
        if self._idle is None:
            await asyncio.to_thread(self._outbox.offer, path)
        else:
            with self._idle.activity():
                await asyncio.to_thread(self._outbox.offer, path)
        await self._read_storage()

    def remove_offer(self, offer_id: str) -> Future:
        return self._submit(self._remove_offer, offer_id)

    async def _remove_offer(self, offer_id: str) -> None:
        await asyncio.to_thread(self._outbox.revoke, offer_id)
        await self._read_storage()

    def send_text(self, text: str) -> Future:
        return self._submit(self._send_text, text)

    async def _send_text(self, text: str) -> None:
        if self._app is None:
            raise ValueError("Start Duet before sending text")
        self._app[TEXT].send(text, source="pc")
        if self._idle is not None:
            self._idle.touch()

    def configure(
        self,
        received_directory: Path | str,
        idle_timeout_seconds: int,
        bind: str | None = None,
        *,
        https: bool | None = None,
    ) -> Future:
        return self._submit(
            self._configure, received_directory, idle_timeout_seconds, bind, https
        )

    async def _configure(
        self,
        received_directory: Path | str,
        idle_timeout_seconds: int,
        bind: str | None,
        https: bool | None,
    ) -> None:
        config, bind, https = self._settings(
            received_directory,
            idle_timeout_seconds,
            bind,
            self._https if https is None else https,
        )
        await asyncio.to_thread(self._save_settings, config, bind, https)
        self._config, self._bind, self._https = config, bind, https
        self._companion.config = config
        if self._idle is not None:
            self._idle.set_timeout(config.idle_timeout_seconds)

    async def _shutdown(self) -> None:
        await asyncio.shield(self._initialized)
        async with self._commands:
            try:
                await self._stop()
            finally:
                self._companion_monitor.cancel()
                self._refresh.cancel()
                self._tick.cancel()
                await asyncio.gather(
                    self._companion_monitor,
                    self._refresh,
                    self._tick,
                    return_exceptions=True,
                )
                async with self._companion_commands:
                    await self._companion.stop()
                self._publish()

    def close(self) -> None:
        """Stop the listener and join the worker before returning."""
        with self._submission_lock:
            if not self._closed:
                self._closed = True
                shutdown = asyncio.run_coroutine_threadsafe(
                    self._shutdown(), self._loop
                )
                try:
                    shutdown.result()
                finally:
                    self._loop.call_soon_threadsafe(self._loop.stop)
                    self._thread.join()
