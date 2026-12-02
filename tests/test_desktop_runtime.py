import asyncio
import hashlib
import json
import socket
import ssl
import time

import pytest
from aiohttp import ClientSession, CookieJar, web
from cryptography import x509
from cryptography.hazmat.primitives import serialization

import duet.desktop_runtime as runtime_module
from duet.core.history import HistoryStore, TransferObserver
from duet.core.outbox import Outbox
from duet.desktop_runtime import DesktopRuntime


def _wait_for(runtime, predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = runtime.snapshot()
        if predicate(state):
            return state
        time.sleep(0.02)
    pytest.fail(f"Snapshot did not reach expected state: {runtime.snapshot()}")


def test_runtime_control_and_http_activity(tmp_path, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    host = "192.168.123.45"
    site = web.TCPSite
    network = runtime_module.NetworkInterface("Wi-Fi", host, "wifi", "private")
    monkeypatch.setattr(runtime_module, "list_network_interfaces", lambda: (network,))
    monkeypatch.setattr(runtime_module, "is_address_assigned", lambda _: True)
    monkeypatch.setattr(
        runtime_module.web,
        "TCPSite",
        lambda runner, **kwargs: site(runner, "127.0.0.1", kwargs["port"]),
    )
    runtime = DesktopRuntime(data_directory=tmp_path, port=port, offer_ttl=2)
    received = tmp_path / "Received"
    source = tmp_path / "offered.bin"
    source.write_bytes(b"duet")

    async def exercise():
        state = runtime.snapshot()
        assert state["running"] and state["url"] == f"http://{host}:{port}"
        client_url = f"http://127.0.0.1:{port}"
        async with ClientSession(
            base_url=client_url,
            cookie_jar=CookieJar(unsafe=True),
            headers={"Host": f"{host}:{port}"},
        ) as phone:
            response = await phone.post("/api/pair", json={"token": state["token"]})
            assert response.status == 200
            fresh = runtime.snapshot()
            assert fresh["token"] != state["token"]
            assert len(fresh["devices"]) == 1

            await asyncio.wrap_future(runtime.send_text("from PC"))
            assert (await (await phone.get("/api/text")).json())["messages"][0][
                "text"
            ] == "from PC"
            assert (
                await phone.post("/api/text", json={"text": "from phone"})
            ).status == 201

            response = await phone.post(
                "/api/uploads", json={"name": "received.bin", "size": 3}
            )
            assert response.status == 201
            upload_id = (await response.json())["upload_id"]
            upload = f"/api/uploads/{upload_id}"
            transfer = await asyncio.to_thread(
                _wait_for, runtime, lambda s: bool(s["transfers"])
            )
            assert transfer["transfers"][0]["direction"] == "upload"
            digest = hashlib.sha256(b"abc").hexdigest()
            assert (
                await phone.put(
                    upload + "/chunks/0",
                    data=b"abc",
                    headers={"X-Chunk-SHA256": digest},
                )
            ).status == 204
            assert (
                await phone.post(upload + "/complete", json={"sha256": digest})
            ).status == 200
            assert (received / "received.bin").read_bytes() == b"abc"

            response = await phone.get("/api/outbox")
            assert response.status == 200
            identity = Outbox(tmp_path / "outbox.sqlite3").list()[0].id
            response = await phone.get(f"/api/files/{identity}")
            assert response.status == 200
            assert await response.read() == b"duet"

            await asyncio.wrap_future(runtime.remove_offer(identity))
            assert runtime.snapshot()["outbox"] == []
            response = await phone.get(f"/api/files/{identity}")
            assert response.status == 404
            assert source.read_bytes() == b"duet"

            await asyncio.wrap_future(runtime.revoke(fresh["devices"][0]["id"]))
            assert (await phone.get("/api/text")).status == 401

    try:
        assert runtime.snapshot()["running"] is False
        assert not (tmp_path / "history.sqlite3").exists()
        runtime.configure(received, 125, host).result(5)
        runtime.offer(source).result(5)
        assert Outbox(tmp_path / "outbox.sqlite3").list()[0].name == source.name
        runtime.start().result(5)
        assert not received.exists()
        asyncio.run(exercise())
        state = _wait_for(
            runtime, lambda s: len(s["history"]) == 2 and len(s["messages"]) == 2
        )
        assert {row["direction"]: row["name"] for row in state["history"]} == {
            "upload": "received.bin",
            "download": source.name,
        }
        assert [message["direction"] for message in state["messages"]] == [
            "outgoing",
            "incoming",
        ]
        next_offer = _wait_for(runtime, lambda s: s["token"] != state["token"])
        assert next_offer["token"]
        runtime.stop().result(5)
        assert runtime.take_received() == ["received.bin"]
        assert runtime.take_received() == []
        assert runtime.snapshot()["token"] is None
        assert runtime.snapshot()["running"] is False
    finally:
        runtime.close()
    assert not runtime._thread.is_alive()

    reopened = DesktopRuntime(data_directory=tmp_path)
    try:
        state = _wait_for(reopened, lambda s: s["idle_timeout_seconds"] == 125)
        assert state["received_directory"] == str(received)
        assert state["bind"] == host
        history = _wait_for(reopened, lambda s: len(s["history"]) == 2)["history"]
        assert {row["direction"]: row["size"] for row in history} == {
            "upload": 3,
            "download": 4,
        }
        assert reopened.take_received() == []
    finally:
        reopened.close()


def test_https_preferences_take_effect_on_next_start_and_survive_restart(
    tmp_path, monkeypatch
):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    host = "192.168.123.45"
    site = web.TCPSite
    network = runtime_module.NetworkInterface("Wi-Fi", host, "wifi", "private")
    monkeypatch.setattr(runtime_module, "list_network_interfaces", lambda: (network,))
    monkeypatch.setattr(runtime_module, "is_address_assigned", lambda _: True)
    monkeypatch.setattr(
        runtime_module.web,
        "TCPSite",
        lambda runner, host, **kwargs: site(runner, "127.0.0.1", **kwargs),
    )
    received = tmp_path / "Received"
    settings_path = tmp_path / "desktop.json"
    settings_path.write_text(
        json.dumps(
            {
                "received_directory": str(received),
                "idle_timeout_seconds": 123,
                "bind": host,
            }
        )
    )

    async def check_https(state):
        certificate = x509.load_der_x509_certificate(
            (tmp_path / "tls" / "duet-root.cer").read_bytes()
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.verify_flags |= ssl.VERIFY_X509_STRICT
        context.load_verify_locations(
            cadata=certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")
        )
        url = f"https://127.0.0.1:{port}"
        async with ClientSession(headers={"Host": f"{host}:{port}"}) as client:
            async with client.post(
                f"{url}/api/pair",
                ssl=context,
                server_hostname=host,
                json={"token": state["token"]},
                headers={"Origin": state["url"]},
            ) as response:
                assert response.status == 200
                assert response.cookies["duet_session"]["secure"]
            async with client.get(
                f"{url}/root-private.pem", ssl=context, server_hostname=host
            ) as response:
                assert response.status == 404

    runtime = DesktopRuntime(data_directory=tmp_path, port=port)
    try:
        assert not runtime.snapshot()["running"]
        runtime.start().result(5)
        state = runtime.snapshot()
        assert state["bind"] == host
        assert state["url"] == f"http://{host}:{port}"
        assert not state["https"]
        assert not (tmp_path / "tls").exists()

        runtime.configure(received, 123, host, https=True).result(5)
        state = runtime.snapshot()
        assert state["https"]
        assert state["url"] == f"http://{host}:{port}"
        assert state["tls_fingerprint"] is None
        assert json.loads(settings_path.read_text())["https"] is True
        runtime.stop().result(5)
        runtime.start().result(5)

        state = runtime.snapshot()
        assert state["url"] == f"https://{host}:{port}"
        assert state["tls_certificate_path"] == str(tmp_path / "tls" / "duet-root.cer")
        fingerprint = state["tls_fingerprint"]
        assert len(fingerprint.split(":")) == 32
        asyncio.run(check_https(state))
    finally:
        runtime.close()

    reopened = DesktopRuntime(data_directory=tmp_path, port=port)
    try:
        state = _wait_for(reopened, lambda s: s["https"])
        assert not state["running"]
        reopened.start().result(5)
        state = reopened.snapshot()
        assert state["tls_fingerprint"] == fingerprint
        asyncio.run(check_https(state))
        reopened.configure(received, 123, host, https=False).result(5)
        assert reopened.snapshot()["url"] == f"https://{host}:{port}"
        reopened.stop().result(5)
        assert reopened.snapshot()["tls_fingerprint"] is None
        reopened.start().result(5)
        assert reopened.snapshot()["url"] == f"http://{host}:{port}"
    finally:
        reopened.close()


def test_history_tracks_completed_and_cancelled_transfers(tmp_path):
    async def exercise():
        history = HistoryStore(tmp_path / "history.sqlite3")
        notices = []
        observer = TransferObserver(history, on_receive=notices.append)
        assert not history.database.exists()
        observer.update("one", "file", "upload", 2, 8)
        assert observer.active()[0]["progress"] == 0.25
        observer.finish("one", "completed")
        observer.finish("one", "completed")
        observer.update("two", "second", "download", 1, 2)
        await observer.flush()
        assert {row["id"]: row["status"] for row in history.list()} == {
            "one": "completed",
            "two": "cancelled",
        }
        assert observer.active() == []
        observer.update("one", "file", "upload", 8, 8)
        observer.finish("one", "completed")
        observer.update("three", "third", "upload", 1, 2)
        await observer.flush()
        assert notices == ["file"]

    asyncio.run(exercise())


def test_history_search_reads_past_latest_page_and_live_updates(tmp_path):
    history = HistoryStore(tmp_path / "history.sqlite3")
    entry = dict(direction="upload", status="completed", size=42)
    history.record(
        dict(entry, id="old", name="Straße_100%.txt", completed_at="2020-01-01")
    )
    for index in range(101):
        history.record(
            dict(entry, id=f"{index}", name="unrelated", completed_at="2021-01-01")
        )
    assert len(history.list()) == 100
    assert all(row["id"] != "old" for row in history.list())

    runtime = DesktopRuntime(data_directory=tmp_path)
    try:
        runtime.search_history("  STRASSE_100%.TXT  ").result(5)
        assert [row["id"] for row in runtime.snapshot()["history"]] == ["old"]
        history.record(
            dict(entry, id="new", name="Straße_100%.txt", completed_at="2022-01-01")
        )
        state = _wait_for(runtime, lambda s: len(s["history"]) == 2)
        assert [row["id"] for row in state["history"]] == ["new", "old"]
        assert runtime.take_received() == []
        runtime.search_history("").result(5)
        assert len(runtime.snapshot()["history"]) == 100
    finally:
        runtime.close()


def test_runtime_refreshes_external_storage_and_closes_queued_work(tmp_path):
    runtime = DesktopRuntime(data_directory=tmp_path)
    other_process = Outbox(tmp_path / "outbox.sqlite3")
    disk_file = tmp_path / "external.txt"
    disk_file.write_text("external", encoding="utf-8")
    try:
        offer = other_process.offer(disk_file)
        state = _wait_for(runtime, lambda s: bool(s["outbox"]))
        assert state["outbox"][0]["id"] == offer.id
        other_process.revoke(offer.id)
        _wait_for(runtime, lambda s: not s["outbox"])

        configuration = runtime.configure(tmp_path / "Incoming", 60)
    finally:
        runtime.close()
    assert configuration.done()
    assert runtime.snapshot()["idle_timeout_seconds"] == 60


@pytest.mark.parametrize("reason", ["idle", "address_changed"])
def test_desktop_listener_stops_automatically(tmp_path, monkeypatch, reason):
    # Poll during the final storage refresh, before the stop command returns.
    read_storage = DesktopRuntime._read_storage
    first_stopped = []

    async def poll_during_stop(runtime):
        if runtime._runner is None and runtime._network is None and was_running:
            runtime._publish()
            first_stopped.append(runtime.snapshot())
        await read_storage(runtime)

    was_running = False
    monkeypatch.setattr(DesktopRuntime, "_read_storage", poll_during_stop)
    network = runtime_module.NetworkInterface(
        "Fixture Wi-Fi", "192.168.98.7", "wifi", "public"
    )
    monkeypatch.setattr(runtime_module, "list_network_interfaces", lambda: (network,))
    monkeypatch.setattr(
        runtime_module, "is_address_assigned", lambda _: reason == "idle"
    )
    real_site = web.TCPSite
    monkeypatch.setattr(
        runtime_module.web,
        "TCPSite",
        lambda runner, **kwargs: real_site(runner, "127.0.0.1", 0),
    )
    runtime = DesktopRuntime(data_directory=tmp_path)
    try:
        runtime.configure(tmp_path / "Received", 1 if reason == "idle" else 120).result(
            5
        )
        runtime.start().result(5)
        state = runtime.snapshot()
        assert state["running"] and state["network_is_public"]
        was_running = True
        assert state["network_addresses"][0]["address"] == network.address
        stopped = _wait_for(runtime, lambda snap: not snap["running"])
        assert stopped["url"] is None and stopped["pin"] is None
        assert (
            first_stopped and first_stopped[0]["stop_reason"] == stopped["stop_reason"]
        )
        assert ("inactivity" if reason == "idle" else "address changed") in stopped[
            "stop_reason"
        ]
    finally:
        runtime.close()
