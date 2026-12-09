"""Tests for the ctrl_tcp client (netstring framing, commands, events, reconnect)."""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from baresip_ctrl import BaresipClient, NetstringDecoder, NetstringError, encode_netstring  # noqa: E402


def ns(obj) -> bytes:
    return encode_netstring(json.dumps(obj).encode())


class TestNetstring:
    def test_roundtrip(self):
        d = NetstringDecoder()
        assert d.feed(encode_netstring(b'{"a":1}')) == [b'{"a":1}']

    def test_chunked_and_multiple(self):
        d = NetstringDecoder()
        data = encode_netstring(b"hello") + encode_netstring(b"world!")
        out = []
        for i in range(len(data)):
            out += d.feed(data[i:i + 1])
        assert out == [b"hello", b"world!"]

    def test_utf8_length_in_bytes(self):
        payload = "Haustür".encode()
        assert NetstringDecoder().feed(encode_netstring(payload)) == [payload]

    def test_missing_comma(self):
        with pytest.raises(NetstringError):
            NetstringDecoder().feed(b"3:abcX")

    def test_bad_length(self):
        with pytest.raises(NetstringError):
            NetstringDecoder().feed(b"x3:abc,")


class FakeBaresip:
    """Minimal ctrl_tcp server: answers commands, can push events."""

    def __init__(self):
        self.received = []
        self.writers = []
        self.server = None
        self.calls = 0

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer):
        self.writers.append(writer)
        dec = NetstringDecoder()
        while True:
            data = await reader.read(1024)
            if not data:
                break
            for raw in dec.feed(data):
                msg = json.loads(raw)
                self.received.append(msg)
                data = f"did {msg['command']}"
                if msg["command"] == "listcalls":
                    data = f"\nUser-Agent: x@y\n--- Active calls ({self.calls}) ---\n"
                writer.write(ns({"response": True, "ok": msg["command"] != "fail",
                                 "data": data, "token": msg.get("token")}))
                await writer.drain()

    async def push(self, obj):
        for w in self.writers:
            w.write(ns(obj))
            await w.drain()

    async def drop_clients(self):
        for w in self.writers:
            w.close()
        self.writers.clear()

    async def stop(self):
        await self.drop_clients()
        self.server.close()
        await self.server.wait_closed()


@pytest.mark.asyncio
async def test_command_and_event():
    srv = FakeBaresip()
    port = await srv.start()
    events = []
    client = BaresipClient("g1", "127.0.0.1", port, on_event=lambda n, m: events.append((n, m)))
    client.start()
    assert await client.wait_connected(2)

    resp = await client.command("dial", "sip:p@10.0.0.1")
    assert resp["ok"] is True and resp["data"] == "did dial"
    assert srv.received[0] == {"command": "dial", "params": "sip:p@10.0.0.1",
                               "token": srv.received[0]["token"]}

    await srv.push({"event": True, "class": "call", "type": "CALL_ESTABLISHED"})
    for _ in range(50):
        if events:
            break
        await asyncio.sleep(0.01)
    assert events == [("g1", {"event": True, "class": "call", "type": "CALL_ESTABLISHED"})]
    await client.stop()
    await srv.stop()


@pytest.mark.asyncio
async def test_concurrent_commands_matched_by_token():
    srv = FakeBaresip()
    port = await srv.start()
    client = BaresipClient("g1", "127.0.0.1", port)
    client.start()
    await client.wait_connected(2)
    r = await asyncio.gather(client.command("hangupall"), client.command("fail"),
                             client.command("listcalls"))
    assert [x["data"] for x in r][:2] == ["did hangupall", "did fail"]
    assert "Active calls (0)" in r[2]["data"]
    assert r[1]["ok"] is False
    await client.stop()
    await srv.stop()


@pytest.mark.asyncio
async def test_command_when_disconnected_raises():
    client = BaresipClient("g1", "127.0.0.1", 1)
    with pytest.raises(ConnectionError):
        await client.command("dial", "sip:x@y")


@pytest.mark.asyncio
async def test_reconnects_after_connection_loss():
    srv = FakeBaresip()
    port = await srv.start()
    client = BaresipClient("g1", "127.0.0.1", port)
    client.start()
    assert await client.wait_connected(2)
    await srv.drop_clients()
    for _ in range(100):
        if not client.connected:
            break
        await asyncio.sleep(0.01)
    assert await client.wait_connected(3)
    resp = await client.command("listcalls")
    assert resp["ok"]
    await client.stop()
    await srv.stop()


async def _wait(cond, n=100):
    for _ in range(n):
        if cond():
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.mark.asyncio
async def test_call_tracking_and_probe():
    srv = FakeBaresip()
    port = await srv.start()
    client = BaresipClient("g1", "127.0.0.1", port)
    client.start()
    await client.wait_connected(2)
    # probe ("listcalls" -> 0 calls) clears the unknown state
    assert await _wait(lambda: not client.maybe_busy)
    await srv.push({"event": True, "class": "call", "type": "CALL_INCOMING", "id": "a1"})
    assert await _wait(lambda: client.maybe_busy)
    await srv.push({"event": True, "class": "call", "type": "CALL_CLOSED", "id": "a1"})
    assert await _wait(lambda: not client.maybe_busy)
    await client.stop()
    await srv.stop()


@pytest.mark.asyncio
async def test_probe_with_running_call_stays_busy():
    srv = FakeBaresip()
    srv.calls = 1
    port = await srv.start()
    client = BaresipClient("g1", "127.0.0.1", port)
    client.start()
    await client.wait_connected(2)
    await asyncio.sleep(0.2)
    assert client.maybe_busy
    client.mark_idle()
    assert not client.maybe_busy
    await client.stop()
    await srv.stop()
