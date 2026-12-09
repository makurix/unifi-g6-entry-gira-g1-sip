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

# awaited inline by the reader, so events reach the app in order - must not block
# (a slow callback delays every response and event of that instance)
EventCallback = Callable[[str, dict], Awaitable[None] | None]
DisconnectCallback = Callable[[str], None]

ACTIVE_CALLS_RE = re.compile(r"Active calls \((\d+)\)")
RECONNECT_MIN_SEC = 0.5
RECONNECT_MAX_SEC = 5.0
# only a connection that held this long resets the reconnect back-off
STABLE_CONNECTION_SEC = 5.0
MAX_NETSTRING_LEN = 1_000_000
MAX_LEN_DIGITS = len(str(MAX_NETSTRING_LEN))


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
                if len(self._buf) > MAX_LEN_DIGITS:
                    raise NetstringError("missing length prefix")
                break
            length_raw = bytes(self._buf[:colon])
            if not length_raw.isdigit():
                raise NetstringError(f"invalid length prefix {length_raw[:20]!r}")
            # checked before int(): thousands of digits would hit Python's int
            # digit limit (plain ValueError) instead of a framing error
            if colon > MAX_LEN_DIGITS:
                raise NetstringError("netstring too long")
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
                 command_timeout: float = 3.0,
                 on_disconnect: DisconnectCallback | None = None) -> None:
        self.name = name
        self.host = host
        self.port = port
        self.on_event = on_event
        # sync, called once per lost established connection (lets the app drop
        # sessions of a restarted baresip); errors are logged and swallowed
        self.on_disconnect = on_disconnect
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
        self._probe_again = False
        # call ids active when 'hangupall' was sent: mark_idle() removes only those,
        # a call that came in right after the hangup stays tracked
        self._hangup_ids: set[str] | None = None
        # +1 per (re)connect: calls seen on an older connection may be gone
        # (baresip restarted) without a CALL_CLOSED ever arriving
        self.generation = 0
        # +1 per lost established connection (same events as on_disconnect)
        self.disconnects = 0

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    @property
    def maybe_busy(self) -> bool:
        """True if this instance has (or might have) a running call."""
        return self._calls_unknown or bool(self._active_calls)

    def mark_idle(self) -> None:
        """Called after a successful 'hangupall': forget the calls it ended."""
        ids, self._hangup_ids = self._hangup_ids, None
        if ids is None:
            self._active_calls.clear()      # no hangupall seen: everything is gone
        else:
            self._active_calls -= ids
        self._calls_unknown = False

    def _start_probe(self) -> None:
        """Probe for running calls; one probe at a time."""
        if self._probe_task is None or self._probe_task.done():
            self._probe_again = False
            self._probe_task = asyncio.create_task(self._probe_calls(), name=f"ctrl-probe-{self.name}")
        else:
            # the running probe's answer may predate the call that just ended
            self._probe_again = True

    async def _probe_calls(self) -> None:
        """After (re)connecting: ask baresip whether calls are running."""
        while True:
            try:
                resp = await self.command("listcalls")
                counts = [int(n) for n in ACTIVE_CALLS_RE.findall(str(resp.get("data", "")))]
                if resp.get("ok") and counts and sum(counts) == 0 and not self._active_calls:
                    self._calls_unknown = False
            except Exception as e:
                logger.debug("%s: listcalls probe failed: %s", self.name, e)
                return
            if not (self._probe_again and self._calls_unknown and not self._active_calls):
                return
            self._probe_again = False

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
        writer = self._writer
        if not writer or not self.connected:
            raise ConnectionError(f"{self.name}: not connected to baresip")
        token = str(next(self._tokens))
        msg = {"command": command, "token": token}
        if params:
            msg["params"] = params
        if command == "hangupall":
            self._hangup_ids = (self._hangup_ids or set()) | self._active_calls
        fut = asyncio.get_running_loop().create_future()
        self._pending[token] = fut
        try:
            # drain() under the timeout too: a frozen baresip with a full send
            # buffer would block it forever
            async with asyncio.timeout(self.command_timeout if timeout is None else timeout):
                writer.write(encode_netstring(json.dumps(msg).encode()))
                await writer.drain()
                return await fut
        finally:
            self._pending.pop(token, None)
            # drain failed/timed out: a connection loss may have set an exception
            # nobody awaits -> retrieve it (no "exception was never retrieved")
            if not fut.done():
                fut.cancel()
            elif not fut.cancelled():
                fut.exception()

    # ------------------------------------------------------------------
    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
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
            # a probe of the old connection may still be winding down: start a fresh one
            if self._probe_task and not self._probe_task.done():
                self._probe_task.cancel()
            self._probe_task = None
            self._start_probe()
            connected_at = loop.time()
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
            except (OSError, ValueError) as e:  # ValueError covers NetstringError
                logger.warning("%s: ctrl_tcp connection error: %s", self.name, e)
            finally:
                self._drop_connection()
            # a baresip that accepts and closes at once must not be hammered every
            # RECONNECT_MIN_SEC: only a connection that held for a while resets the back-off
            if loop.time() - connected_at >= STABLE_CONNECTION_SEC:
                delay = RECONNECT_MIN_SEC
            if not self._closing:
                logger.warning("%s: lost connection to baresip, reconnecting in %.3g s",
                               self.name, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX_SEC)

    def _drop_connection(self) -> None:
        self._connected.clear()
        was_connected = self._writer is not None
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
        if was_connected:               # _writer is reset above -> fires once per connection
            self.disconnects += 1
            if self.on_disconnect:
                try:
                    self.on_disconnect(self.name)
                except Exception:
                    logger.exception("%s: disconnect callback failed", self.name)

    async def _dispatch(self, raw: bytes) -> None:
        """Handle one message. on_event is awaited inline (keeps the event order),
        so it must return quickly and hand longer work to a task."""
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
                # the calls found by the connect probe may just have ended: ask again,
                # otherwise every ring pays for a needless 'hangupall'
                if self._calls_unknown and not self._active_calls and self.connected:
                    self._start_probe()
        if msg.get("event") and self.on_event:
            try:
                res = self.on_event(self.name, msg)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                logger.exception("%s: event callback failed", self.name)
