"""Tests for the ctrl_tcp client (netstring framing, commands, events, reconnect)."""
import asyncio
import gc
import json
import logging
import os
import re
import socket
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import baresip_ctrl  # noqa: E402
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

    def test_huge_length_prefix_is_a_framing_error(self):
        # thousands of digits would hit Python's int digit limit (plain ValueError)
        with pytest.raises(NetstringError):
            NetstringDecoder().feed(b"1" * 5000 + b":x,")

    def test_length_prefix_longer_than_7_digits_rejected(self):
        with pytest.raises(NetstringError):
            NetstringDecoder().feed(b"00000003:abc,")


class FakeBaresip:
    """Minimal ctrl_tcp server: answers commands, can push events."""

    def __init__(self):
        self.received = []
        self.writers = []
        self.server = None
        self.calls = 0
        self.calls_seq = []     # per-listcalls call counts, then self.calls
        self.extra = {}         # command -> events sent once, in the same write as its response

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
                    n = self.calls_seq.pop(0) if self.calls_seq else self.calls
                    data = f"\nUser-Agent: x@y\n--- Active calls ({n}) ---\n"
                out = ns({"response": True, "ok": msg["command"] != "fail",
                          "data": data, "token": msg.get("token")})
                out += b"".join(ns(e) for e in self.extra.pop(msg["command"], []))
                writer.write(out)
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


def call_event(etype, call_id):
    return {"event": True, "class": "call", "type": etype, "id": call_id}


async def connected_client(srv, **kw):
    port = await srv.start()
    client = BaresipClient("g1", "127.0.0.1", port, **kw)
    client.start()
    assert await client.wait_connected(2)
    return client


# ------------------------------------------------------------------ command timeout
@pytest.mark.asyncio
async def test_hanging_drain_is_under_the_command_timeout():
    srv = FakeBaresip()
    client = await connected_client(srv)

    async def hang():
        await asyncio.Event().wait()    # frozen baresip, send buffer full
    client._writer.drain = hang
    task = asyncio.create_task(client.command("dial", "sip:x@y", timeout=0.1))
    done, _ = await asyncio.wait({task}, timeout=1)
    if not done:
        task.cancel()
    assert task in done, "command() hung in drain()"
    assert isinstance(task.exception(), TimeoutError)
    await client.stop()
    await srv.stop()


@pytest.mark.asyncio
async def test_failed_drain_leaves_no_unretrieved_future_exception():
    srv = FakeBaresip()
    client = await connected_client(srv)
    errors = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: errors.append(ctx["message"]))

    async def broken_drain():
        client._drop_connection()       # reader noticed the loss meanwhile
        raise ConnectionResetError("reset")
    client._writer.drain = broken_drain
    try:
        await client.command("dial", "sip:x@y")
    except ConnectionResetError:
        pass
    else:
        pytest.fail("no error")
    gc.collect()
    assert errors == []
    await client.stop()
    await srv.stop()


@pytest.mark.asyncio
async def test_zero_timeout_is_not_the_default():
    srv = FakeBaresip()
    client = await connected_client(srv)
    with pytest.raises(TimeoutError):
        await client.command("listcalls", timeout=0)
    await client.stop()
    await srv.stop()


# ------------------------------------------------------------------ reconnect / back-off
class AcceptAndClose:
    """baresip that accepts and drops every connection at once."""

    def __init__(self):
        self.times = []

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer):
        self.times.append(asyncio.get_running_loop().time())
        writer.close()

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()


@pytest.mark.asyncio
async def test_backoff_grows_when_connections_drop_at_once(monkeypatch):
    monkeypatch.setattr(baresip_ctrl, "RECONNECT_MIN_SEC", 0.02)
    monkeypatch.setattr(baresip_ctrl, "RECONNECT_MAX_SEC", 0.16)
    srv = AcceptAndClose()
    client = BaresipClient("g1", "127.0.0.1", await srv.start())
    client.start()
    assert await _wait(lambda: len(srv.times) >= 5, 200)
    await client.stop()
    await srv.stop()
    gaps = [b - a for a, b in zip(srv.times, srv.times[1:], strict=False)]
    # 0.02, 0.04, 0.08, 0.16 s - not 0.02 s forever
    assert gaps[3] >= 0.15, gaps


@pytest.mark.asyncio
async def test_stable_connection_resets_backoff(monkeypatch, caplog):
    monkeypatch.setattr(baresip_ctrl, "RECONNECT_MIN_SEC", 0.02)
    monkeypatch.setattr(baresip_ctrl, "STABLE_CONNECTION_SEC", 0.0)   # every connection "held"
    caplog.set_level(logging.WARNING, logger="gira-bridge.ctrl")
    srv = AcceptAndClose()
    client = BaresipClient("g1", "127.0.0.1", await srv.start())
    client.start()
    assert await _wait(lambda: len(srv.times) >= 4, 200)
    await client.stop()
    await srv.stop()
    delays = [float(m.group(1)) for r in caplog.records
              if (m := re.search(r"reconnecting in ([\d.]+) s", r.getMessage()))]
    assert len(delays) >= 3 and set(delays) == {0.02}


@pytest.mark.asyncio
async def test_decoder_value_error_reconnects(monkeypatch):
    monkeypatch.setattr(baresip_ctrl, "RECONNECT_MIN_SEC", 0.01)

    class BrokenOnce(NetstringDecoder):
        raised = False

        def feed(self, data):
            if not BrokenOnce.raised:
                BrokenOnce.raised = True
                raise ValueError("boom")
            return super().feed(data)
    monkeypatch.setattr(baresip_ctrl, "NetstringDecoder", BrokenOnce)
    srv = FakeBaresip()
    client = await connected_client(srv)
    # the probe answer hits the broken decoder -> the reader must survive and reconnect
    assert await _wait(lambda: client.generation >= 2 and client.connected)
    assert (await client.command("listcalls"))["ok"]
    await client.stop()
    await srv.stop()


# ------------------------------------------------------------------ call tracking
@pytest.mark.asyncio
async def test_probe_again_when_the_unknown_calls_ended():
    srv = FakeBaresip()
    srv.calls = 1                       # a call is running when we connect
    client = await connected_client(srv)
    await client._probe_task
    assert client.maybe_busy
    srv.calls = 0
    await srv.push(call_event("CALL_CLOSED", "pre"))
    await srv.push(call_event("CALL_CLOSED", "pre2"))
    assert await _wait(lambda: not client.maybe_busy)
    # one probe at a time
    assert [m["command"] for m in srv.received] == ["listcalls", "listcalls"]
    await client.stop()
    await srv.stop()


@pytest.mark.asyncio
async def test_probe_again_when_the_call_ends_right_behind_the_probe_answer():
    srv = FakeBaresip()
    srv.calls_seq = [1]                 # first probe still sees the call ...
    srv.extra["listcalls"] = [call_event("CALL_CLOSED", "pre")]   # ... that ends right after
    client = await connected_client(srv)
    assert await _wait(lambda: not client.maybe_busy)
    assert [m["command"] for m in srv.received] == ["listcalls", "listcalls"]
    await client.stop()
    await srv.stop()


@pytest.mark.asyncio
async def test_mark_idle_keeps_a_call_that_arrived_after_hangupall():
    srv = FakeBaresip()
    client = await connected_client(srv)
    await client._probe_task
    await srv.push(call_event("CALL_INCOMING", "old"))
    assert await _wait(lambda: client.maybe_busy)
    # a new call comes in right behind the hangupall answer (same read chunk)
    srv.extra["hangupall"] = [call_event("CALL_INCOMING", "new")]
    assert (await client.command("hangupall"))["ok"]
    client.mark_idle()
    assert client.maybe_busy
    assert client._active_calls == {"new"}
    await client.stop()
    await srv.stop()


# ------------------------------------------------------------------ on_disconnect
@pytest.mark.asyncio
async def test_on_disconnect_once_per_lost_connection(monkeypatch):
    monkeypatch.setattr(baresip_ctrl, "RECONNECT_MIN_SEC", 0.01)
    calls = []
    srv = FakeBaresip()
    client = await connected_client(srv, on_disconnect=calls.append)
    assert calls == [] and client.disconnects == 0
    await srv.drop_clients()
    assert await _wait(lambda: client.generation == 2 and client.connected)
    assert calls == ["g1"] and client.disconnects == 1
    await client.stop()
    await srv.stop()


@pytest.mark.asyncio
async def test_on_disconnect_not_called_for_failed_connects(monkeypatch):
    monkeypatch.setattr(baresip_ctrl, "RECONNECT_MIN_SEC", 0.01)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                           # nobody listens there
    calls = []
    client = BaresipClient("g1", "127.0.0.1", port, on_disconnect=calls.append)
    client.start()
    await asyncio.sleep(0.1)            # several failed attempts
    await client.stop()
    assert calls == [] and client.disconnects == 0


@pytest.mark.asyncio
async def test_on_disconnect_errors_are_swallowed(monkeypatch, caplog):
    monkeypatch.setattr(baresip_ctrl, "RECONNECT_MIN_SEC", 0.01)

    def boom(name):
        raise RuntimeError("callback broken")
    srv = FakeBaresip()
    client = await connected_client(srv, on_disconnect=boom)
    await srv.drop_clients()
    assert await _wait(lambda: client.generation == 2 and client.connected)
    await client.stop()                 # fires the callback again: must not raise
    await srv.stop()
    assert client.disconnects == 2
    assert any("disconnect callback failed" in r.getMessage() for r in caplog.records)
