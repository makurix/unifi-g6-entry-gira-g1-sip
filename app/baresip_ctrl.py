"""
Async client for baresip's ctrl_tcp module.

ctrl_tcp speaks JSON wrapped in netstrings ("<len>:<json>,") over TCP:
  - commands:  {"command": "dial", "params": "sip:...", "token": "7"}
  - responses: {"response": true, "ok": true, "data": "...", "token": "7"}
  - events:    {"event": true, "class": "call", "type": "CALL_ESTABLISHED",
                "direction": "outgoing", "peeruri": "sip:...", "id": "...",
                "param": "..."}

The client keeps one persistent connection per baresip instance, reconnects
automatically and forwards every event to a callback.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
from collections.abc import Awaitable, Callable

logger = logging.getLogger("gira-bridge.ctrl")

EventCallback = Callable[[str, dict], Awaitable[None] | None]

ACTIVE_CALLS_RE = re.compile(r"Active calls \((\d+)\)")
RECONNECT_MIN_SEC = 0.5
RECONNECT_MAX_SEC = 5.0
MAX_NETSTRING_LEN = 1_000_000


class NetstringError(ValueError):
    pass


def encode_netstring(payload: bytes) -> bytes:
    return str(len(payload)).encode() + b":" + payload + b","


class NetstringDecoder:
    """Incremental netstring decoder: feed() bytes, get complete payloads."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        self._buf.extend(data)
        out: list[bytes] = []
        while True:
            colon = self._buf.find(b":")
            if colon == -1:
                if len(self._buf) > 10:
                    raise NetstringError("missing length prefix")
                break
            length_raw = bytes(self._buf[:colon])
            if not length_raw.isdigit():
                raise NetstringError(f"invalid length prefix {length_raw!r}")
            length = int(length_raw)
            if length > MAX_NETSTRING_LEN:
                raise NetstringError("netstring too long")
            end = colon + 1 + length
            if len(self._buf) < end + 1:
                break  # wait for more data
            if self._buf[end:end + 1] != b",":
                raise NetstringError("missing trailing comma")
            out.append(bytes(self._buf[colon + 1:end]))
            del self._buf[:end + 1]
        return out


class BaresipClient:
    """Persistent ctrl_tcp connection to one baresip instance."""

    def __init__(self, name: str, host: str, port: int,
                 on_event: EventCallback | None = None,
                 command_timeout: float = 3.0) -> None:
        self.name = name
        self.host = host
        self.port = port
        self.on_event = on_event
        self.command_timeout = command_timeout
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._tokens = itertools.count(1)
        self._task: asyncio.Task | None = None
        self._connected = asyncio.Event()
        self._closing = False
        # call tracking -> lets the ring sequence skip the pre-dial hangup
        self._active_calls: set[str] = set()
        self._calls_unknown = True
        self._probe_task: asyncio.Task | None = None
        # +1 per (re)connect: calls seen on an older connection may be gone
        # (baresip restarted) without a CALL_CLOSED ever arriving
        self.generation = 0

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    @property
    def maybe_busy(self) -> bool:
        """True if this instance has (or might have) a running call."""
        return self._calls_unknown or bool(self._active_calls)

    def mark_idle(self) -> None:
        """Called after a successful 'hangupall'."""
        self._active_calls.clear()
        self._calls_unknown = False

    async def _probe_calls(self) -> None:
        """After (re)connecting: ask baresip whether calls are running."""
        try:
            resp = await self.command("listcalls")
            counts = [int(n) for n in ACTIVE_CALLS_RE.findall(str(resp.get("data", "")))]
            if resp.get("ok") and counts and sum(counts) == 0 and not self._active_calls:
                self._calls_unknown = False
        except Exception as e:
            logger.debug("%s: listcalls probe failed: %s", self.name, e)

    def start(self) -> None:
        if self._task is None:
            self._closing = False
            self._task = asyncio.create_task(self._run(), name=f"ctrl-{self.name}")

    async def stop(self) -> None:
        self._closing = True
        if self._probe_task:
            self._probe_task.cancel()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self._drop_connection()

    async def wait_connected(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._connected.wait(), timeout)
            return True
        except TimeoutError:
            return False

    async def command(self, command: str, params: str = "",
                      timeout: float | None = None) -> dict:
        """Send a command, return the response dict. Raises ConnectionError
        if not connected and TimeoutError if baresip does not answer."""
        if not self._writer or not self.connected:
            raise ConnectionError(f"{self.name}: not connected to baresip")
        token = str(next(self._tokens))
        msg = {"command": command, "token": token}
        if params:
            msg["params"] = params
        fut = asyncio.get_running_loop().create_future()
        self._pending[token] = fut
        try:
            self._writer.write(encode_netstring(json.dumps(msg).encode()))
            await self._writer.drain()
            return await asyncio.wait_for(fut, timeout or self.command_timeout)
        finally:
            self._pending.pop(token, None)

    # ------------------------------------------------------------------
    async def _run(self) -> None:
        delay = RECONNECT_MIN_SEC
        while not self._closing:
            try:
                reader, writer = await asyncio.open_connection(self.host, self.port)
            except OSError as e:
                logger.debug("%s: connect to %s:%s failed: %s",
                             self.name, self.host, self.port, e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX_SEC)
                continue

            self._writer = writer
            self.generation += 1
            self._calls_unknown = True
            self._active_calls.clear()
            self._connected.set()
            self._probe_task = asyncio.create_task(self._probe_calls())
            delay = RECONNECT_MIN_SEC
            logger.info("%s: connected to baresip ctrl_tcp %s:%s",
                        self.name, self.host, self.port)
            decoder = NetstringDecoder()
            try:
                while True:
                    data = await reader.read(4096)
                    if not data:
                        break
                    for raw in decoder.feed(data):
                        await self._dispatch(raw)
            except asyncio.CancelledError:
                raise
            except (OSError, NetstringError) as e:
                logger.warning("%s: ctrl_tcp connection error: %s", self.name, e)
            finally:
                self._drop_connection()
            if not self._closing:
                logger.warning("%s: lost connection to baresip, reconnecting", self.name)
                await asyncio.sleep(delay)

    def _drop_connection(self) -> None:
        self._connected.clear()
        if self._writer:
            try:
                self._writer.close()
            except Exception:
                pass
        self._writer = None
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError(f"{self.name}: connection lost"))
        self._pending.clear()

    async def _dispatch(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("%s: invalid JSON from baresip: %r", self.name, raw[:200])
            return
        if not isinstance(msg, dict):
            return
        if msg.get("response"):
            fut = self._pending.get(str(msg.get("token")))
            if fut and not fut.done():
                fut.set_result(msg)
            return
        if msg.get("event") and msg.get("class") == "call":
            call_id, etype = msg.get("id"), msg.get("type")
            if etype in ("CALL_INCOMING", "CALL_OUTGOING") and call_id:
                self._active_calls.add(call_id)
            elif etype == "CALL_CLOSED":
                if call_id:
                    self._active_calls.discard(call_id)
        if msg.get("event") and self.on_event:
            try:
                res = self.on_event(self.name, msg)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                logger.exception("%s: event callback failed", self.name)
