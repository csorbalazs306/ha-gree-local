"""Protocol tests for the Gree Local server (no Home Assistant needed)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import datetime as dt
import importlib.util
import json
from pathlib import Path
import ssl
import sys
import types

import pytest

PKG_DIR = Path(__file__).parent.parent / "custom_components" / "gree_local"

# Load const.py and server.py as a package without running __init__.py (which imports HA).
_pkg = types.ModuleType("gds")
_pkg.__path__ = [str(PKG_DIR)]
sys.modules["gds"] = _pkg
for _name in ("const", "server"):
    _spec = importlib.util.spec_from_file_location(f"gds.{_name}", PKG_DIR / f"{_name}.py")
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[f"gds.{_name}"] = _mod
    _spec.loader.exec_module(_mod)

const = sys.modules["gds.const"]
server = sys.modules["gds.server"]

MAC = "c039378a04e0"


def _config(mode: str, ports: tuple[int, int, int]) -> dict:
    return {
        const.CONF_EXTERNAL_IP: "192.168.1.10",
        const.CONF_DOMAIN_NAME: "eu.dis.gree.com",
        const.CONF_TCP_PORT: ports[0],
        const.CONF_TLS_PORT: ports[1],
        const.CONF_MQTT_MODE: mode,
        const.CONF_MQTT_PORT: ports[2],
        const.CONF_MQTT_HOLD: 0,
    }


def _free_ports(n: int) -> tuple[int, ...]:
    import socket

    socks = [socket.socket() for _ in range(n)]
    for s in socks:
        s.bind(("127.0.0.1", 0))
    ports = tuple(s.getsockname()[1] for s in socks)
    for s in socks:
        s.close()
    return ports


def _encrypted(obj: dict) -> str:
    pack = server._aes_ecb_encrypt(json.dumps(obj))
    return json.dumps({"t": "pack", "i": 1, "uid": 0, "cid": MAC, "tcid": "", "pack": pack})


def _decode(line: bytes) -> dict:
    msg = json.loads(line)
    if msg.get("t") == "pack":
        return json.loads(server._aes_ecb_decrypt(msg["pack"]))
    return msg


async def _talk(port: int, tls: bool, messages: list[str]) -> list[dict]:
    ctx = None
    if tls:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=ctx)
    try:
        replies = []
        for message in messages:
            writer.write(message.encode() + b"\n")
            await writer.drain()
            replies.append(_decode(await asyncio.wait_for(reader.readline(), 5)))
        return replies
    finally:
        writer.close()
        with suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), 5)


@pytest.fixture(scope="module")
def ssl_context(tmp_path_factory):
    return server.build_ssl_context(str(tmp_path_factory.mktemp("ssl")))


def test_aes_roundtrip():
    text = json.dumps({"t": "dis", "mac": MAC})
    assert server._aes_ecb_decrypt(server._aes_ecb_encrypt(text)) == text


def test_certificate_is_reused(tmp_path):
    server.build_ssl_context(str(tmp_path))
    first = (tmp_path / server.CERT_FILE).read_bytes()
    server.build_ssl_context(str(tmp_path))
    assert (tmp_path / server.CERT_FILE).read_bytes() == first


@pytest.mark.parametrize(
    ("mode", "expected_host"),
    [
        (const.MQTT_MODE_LOCAL, "192.168.1.10"),
        (const.MQTT_MODE_UNRESOLVABLE, const.UNRESOLVABLE_MQTT_HOST),
        (const.MQTT_MODE_NONE, None),
    ],
)
def test_dis_over_tls(ssl_context, mode, expected_host):
    async def run():
        ports = _free_ports(3)
        srv = server.GreeLocalServer(_config(mode, ports), ssl_context)
        await srv.start()
        try:
            (reply,) = await _talk(ports[1], True, [_encrypted({"t": "dis", "mac": MAC, "p": 1, "needMqtt": 1})])
        finally:
            await srv.stop()
        assert reply["t"] == "svr"
        assert reply["ip"] == "192.168.1.10"
        assert reply["ip2"] == "192.168.1.10"
        assert reply["Ip3"] == "192.168.1.10"
        assert reply["host"] == "eu.dis.gree.com"
        assert reply["udpPort"] == ports[1]
        assert reply["tcpPort"] == ports[1]
        assert reply["protocol"] == ""
        if expected_host is None:
            assert "mqttInfo" not in reply
        else:
            assert reply["mqttInfo"]["host"] == expected_host
            assert reply["mqttInfo"]["port"] == ports[2]
            assert reply["mqttInfo"]["username"] == MAC
            assert reply["mqttInfo"]["password"] == "gree-local"
        assert srv.devices[MAC]["need_mqtt"] is True

    asyncio.run(run())


def test_dis_over_tcp_without_mqtt(ssl_context):
    async def run():
        ports = _free_ports(3)
        srv = server.GreeLocalServer(_config(const.MQTT_MODE_LOCAL, ports), ssl_context)
        await srv.start()
        try:
            (reply,) = await _talk(ports[0], False, [_encrypted({"t": "dis", "mac": MAC})])
        finally:
            await srv.stop()
        assert reply["protocol"] == "TCP"
        assert reply["ip2"] == "192.168.1.10"
        assert reply["Ip3"] == "192.168.1.10"
        assert reply["host"] == "eu.dis.gree.com"
        assert reply["udpPort"] == ports[0]
        assert reply["tcpPort"] == ports[0]
        assert "mqttInfo" not in reply
        assert srv.devices[MAC]["need_mqtt"] is False

    asyncio.run(run())


def test_login_time_heartbeat_session(ssl_context):
    async def run():
        ports = _free_ports(3)
        srv = server.GreeLocalServer(_config(const.MQTT_MODE_LOCAL, ports), ssl_context)
        await srv.start()
        try:
            replies = await _talk(
                ports[1],
                True,
                [
                    json.dumps({"t": "devLogin", "mac": MAC}),
                    json.dumps({"t": "tm"}),
                    json.dumps({"t": "hb", "cid": MAC}),
                ],
            )
        finally:
            await srv.stop()
        assert replies[0] == {"t": "loginRes", "r": 200, "cid": "0439e037c0", "uid": 0}
        assert replies[1]["t"] == "tm"
        dt.datetime.strptime(replies[1]["time"], "%Y-%m-%d %H:%M:%S")
        assert replies[2] == {"t": "hbok"}
        session = srv.devices[MAC]
        assert isinstance(session["last_login"], (int, float))
        assert isinstance(session["last_heartbeat"], (int, float))
        assert session["last_login"] <= session["last_heartbeat"]

    asyncio.run(run())


def test_port_in_use_raises(ssl_context):
    async def run():
        ports = _free_ports(3)
        blocker = await asyncio.start_server(lambda r, w: None, "0.0.0.0", ports[1])
        srv = server.GreeLocalServer(_config(const.MQTT_MODE_LOCAL, ports), ssl_context)
        try:
            with pytest.raises(OSError):
                await srv.start()
            rebound = await asyncio.start_server(lambda r, w: None, "0.0.0.0", ports[0])
            rebound.close()
            await rebound.wait_closed()
        finally:
            blocker.close()
            await blocker.wait_closed()

    asyncio.run(run())


def test_malformed_messages_do_not_crash_server(ssl_context):
    async def run():
        ports = _free_ports(3)
        srv = server.GreeLocalServer(_config(const.MQTT_MODE_LOCAL, ports), ssl_context)
        await srv.start()
        loop = asyncio.get_running_loop()
        unhandled: list[dict] = []
        loop.set_exception_handler(lambda loop, context: unhandled.append(context))
        try:
            malformed = [
                "[]",
                "[" * 5000 + "0" + "]" * 5000,
                json.dumps({"t": "pack", "i": 1, "pack": 123}),
                json.dumps({"t": "devLogin", "mac": None}),
                json.dumps({"t": "devLogin", "mac": 5}),
                json.dumps({"t": "dis", "mac": []}),
                json.dumps({"t": "hb", "cid": []}),
            ]
            for payload in malformed:
                reader, writer = await asyncio.open_connection("127.0.0.1", ports[0])
                try:
                    writer.write(payload.encode() + b"\n")
                    await writer.drain()
                    assert await asyncio.wait_for(reader.read(), 5) == b""
                finally:
                    writer.close()
                    with suppress(Exception):
                        await asyncio.wait_for(writer.wait_closed(), 5)
            (reply,) = await _talk(ports[0], False, [_encrypted({"t": "dis", "mac": MAC})])
        finally:
            await srv.stop()
        assert reply["t"] == "svr"
        assert srv._tasks == set()
        assert unhandled == []

    asyncio.run(run())


@pytest.mark.parametrize("hold", ["bogus", None, float("nan"), float("inf"), -5, 10**400, 301, 1e300])
def test_invalid_mqtt_hold_is_treated_as_zero(ssl_context, hold):
    async def run():
        ports = _free_ports(3)
        cfg = _config(const.MQTT_MODE_LOCAL, ports)
        cfg[const.CONF_MQTT_HOLD] = hold
        srv = server.GreeLocalServer(cfg, ssl_context)
        await srv.start()
        loop = asyncio.get_running_loop()
        unhandled: list[dict] = []
        loop.set_exception_handler(lambda loop, context: unhandled.append(context))
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", ports[2])
            try:
                assert await asyncio.wait_for(reader.read(1), 2) == b""
            finally:
                writer.close()
                with suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), 5)
        finally:
            await srv.stop()
        assert unhandled == []

    asyncio.run(run())


def test_stop_cancels_active_mqtt_sink(ssl_context):
    async def run():
        ports = _free_ports(3)
        cfg = _config(const.MQTT_MODE_LOCAL, ports)
        cfg[const.CONF_MQTT_HOLD] = 60
        srv = server.GreeLocalServer(cfg, ssl_context)
        await srv.start()
        _, writer = await asyncio.open_connection("127.0.0.1", ports[2])
        try:
            await asyncio.sleep(0.05)
            await asyncio.wait_for(srv.stop(), 2)
            assert srv._tasks == set()
        finally:
            writer.close()
            with suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), 2)

    asyncio.run(run())


def test_missing_optional_config_keys_do_not_leak(ssl_context):
    async def run():
        ports = _free_ports(3)
        cfg = _config(const.MQTT_MODE_LOCAL, ports)
        del cfg[const.CONF_MQTT_MODE]
        del cfg[const.CONF_EXTERNAL_IP]
        del cfg[const.CONF_DOMAIN_NAME]
        srv = server.GreeLocalServer(cfg, ssl_context)
        await srv.start()
        try:
            assert len(srv._servers) == 2
        finally:
            await srv.stop()
        for port in ports[:2]:
            rebound = await asyncio.start_server(lambda r, w: None, "0.0.0.0", port)
            rebound.close()
            await rebound.wait_closed()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 5000), (None, 5000), ("", 5000), (True, 5000), (65536, 5000), (5001, 5001)],
)
def test_port_sanitization(value, expected):
    assert server._valid_port(value, 5000) == expected


@pytest.mark.parametrize("mqtt_port", [float("inf"), True, 5000.9, "5000", None, 0, 65536])
def test_survives_corrupt_mqtt_port(ssl_context, mqtt_port):
    srv = server.GreeLocalServer(
        {
            const.CONF_MQTT_MODE: const.MQTT_MODE_UNRESOLVABLE,
            const.CONF_MQTT_PORT: mqtt_port,
        },
        ssl_context,
    )
    reply, _, _ = srv._reply({"t": "dis", "mac": MAC, "needMqtt": 1}, False, False, ("192.168.1.2", 1))
    assert reply is not None
    assert reply["mqttInfo"]["port"] == const.DEFAULT_MQTT_PORT
    assert reply["host"] == const.DEFAULT_DOMAIN_NAME
    assert reply["tcpPort"] == const.DEFAULT_TCP_PORT


def test_rejected_set_is_bounded(ssl_context):
    srv = server.GreeLocalServer(_config(const.MQTT_MODE_LOCAL, (1, 2, 3)), ssl_context)

    class Writer:
        def __init__(self, host: str) -> None:
            self.host = host

        def get_extra_info(self, name: str):
            return (self.host, 1234) if name == "peername" else None

        def close(self) -> None:
            pass

    for i in range(2000):
        srv._reject_non_lan(Writer(f"8.{i >> 16}.{(i >> 8) & 255}.{i & 255}"))
    assert len(srv._rejected) <= 1024


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("192.168.0.170", True),
        ("10.1.2.3", True),
        ("172.16.5.5", True),
        ("127.0.0.1", True),
        ("::1", True),
        ("fe80::1%en0", True),
        ("::ffff:192.168.1.5", True),
        ("8.8.8.8", False),
        ("3.67.116.8", False),
        ("2a00:1450:4001::200e", False),
        ("::ffff:8.8.8.8", False),
        (None, False),
        ("not-an-ip", False),
    ],
)
def test_only_lan_addresses_are_served(host, allowed):
    assert server.is_lan_address(host) is allowed
