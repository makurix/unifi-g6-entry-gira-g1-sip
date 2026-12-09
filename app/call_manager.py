"""
Ring sequence for the Gira G1 panels, driven by baresip call events.

Behaviour (like a ring group):
  1. Clear a running call on an instance only if it has one (e.g. a G1
     "show video" session) - otherwise dial immediately (fast path).
  2. Dial all configured panels in parallel.
  3. Nobody answers within ring_timeout          -> hang up everywhere.
     One panel answers (CALL_ESTABLISHED)        -> stop ringing on the others,
                                                    talk for at most max_talk.
     The answering panel hangs up (CALL_CLOSED)  -> done.
     Every panel rejects / fails                 -> done early.
  4. The visitor rings again while the panels still ring -> ring them anew, so
     the G1 plays its ringtone again (it plays it only once per call).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

logger = logging.getLogger("gira-bridge.call")

HANGUP_SETTLE_DELAY = 0.3   # only used when an old session had to be torn down
RING_AGAIN_MIN_SEC = 3.0    # a visitor hammering the button re-rings at most every 3 s
RING_AGAIN_SETTLE = 2.0     # max wait for the old calls to close before dialling again
RING_AGAIN = "_ring_again"  # queue markers (not baresip instance names)
RETRY_DONE = "_retry_done"
MAX_RINGS = 5               # 1 + up to 4 re-rings - a prankster cannot ring for ever
EARLY_FAIL_SEC = 2.0        # a call that fails this soon, before ringing, is retried once
EARLY_RETRY_DELAY = 0.3
CALL_ID_RE = re.compile(r"call id:\s*(\S+)")    # in baresip's answer to "dialdir"
SIP_ANSWER_RE = re.compile(r"^[1-6]\d\d\b")   # "486 Busy Here", "603 Decline" = the panel's answer


def session_time_limit(ring_timeout: float, max_talk: float) -> float:
    """Upper bound of RingSession.run(): every ring (incl. re-rings, each with up to
    ~5 s of hang-up/redial overhead), the conversation and the final hang-up.
    Only a safety net for a hanging session - it must never cut a normal call."""
    return MAX_RINGS * (ring_timeout + 5) + max_talk + 30


@dataclass
class Panel:
    name: str          # "g1" / "g2" (= baresip instance)
    uri: str           # sip:...@...
    client: object     # BaresipClient (duck-typed for tests)


@dataclass
class RingResult:
    outcome: str                       # answered | timeout | rejected | no_panels
    answered_by: str | None = None
    duration_sec: float = 0.0
    setup_ms: int = 0                  # start -> dial sent
    states: dict = field(default_factory=dict)
    unresponsive: list = field(default_factory=list)   # instances whose baresip did not answer
    rings: int = 1                     # 1 + number of times the visitor rang again


class RingSession:
    def __init__(self, panels: list[Panel], ring_timeout: float, max_talk: float,
                 settle_delay: float = HANGUP_SETTLE_DELAY,
                 on_answered: Callable[[str], Awaitable[None]] | None = None,
                 on_finished: Callable[[], Awaitable[None]] | None = None,
                 with_video: bool = True) -> None:
        self.panels = panels
        self.on_answered = on_answered      # e.g. start talkback for that panel
        self.on_finished = on_finished      # e.g. stop talkback
        self.ring_timeout = ring_timeout
        self.max_talk = max_talk
        self.settle_delay = settle_delay
        # Video only towards the panel (the G1 has no camera), audio both ways.
        # Without a camera picture the panels still ring, as an audio call.
        self.dial_params = f"audio=sendrecv video={'sendonly' if with_video else 'inactive'}"
        self.unresponsive: set[str] = set()
        self._hook_task: asyncio.Task | None = None
        self.events: asyncio.Queue = asyncio.Queue()
        self.state = "starting"            # starting | ringing | talking | done
        self.answered_by: str | None = None
        self.rings = 1
        self._last_dial = 0.0
        self._retried: set[str] = set()
        self._queued_rings = 0
        self._retries: dict[str, asyncio.Task] = {}     # instance -> pending early retry
        self._call_ids: dict[str, str | None] = {}      # instance -> id of the call we track
        self._old_ids: set[str] = set()                 # calls we are done with

    def ring_again(self) -> bool:
        """The visitor pressed the button again. While the panels still ring, ring them
        anew; returns False if that is not possible now (answered, or pressed again
        within RING_AGAIN_MIN_SEC)."""
        now = time.monotonic()
        if (self.state != "ringing" or now - self._last_dial < RING_AGAIN_MIN_SEC
                or self.rings + self._queued_rings >= MAX_RINGS):
            return False
        self._queued_rings += 1
        self._last_dial = now
        self.events.put_nowait((RING_AGAIN, {}))
        return True

    def push_event(self, instance: str, msg: dict) -> None:
        """Called by the app for every baresip event while the session runs."""
        self.events.put_nowait((instance, msg))

    async def _command(self, panel: Panel, command: str, params: str = "") -> dict | None:
        """Send a command to a panel's baresip; its response, or None on any failure."""
        try:
            resp = await panel.client.command(command, params)
        except TimeoutError:
            # connected but silent = baresip hangs -> the app restarts that instance
            self.unresponsive.add(panel.name)
            logger.error("%s: '%s' not answered by baresip", panel.name, command)
            return None
        except Exception as e:  # ConnectionError
            logger.error("%s: '%s' error: %s", panel.name, command, e)
            return None
        if not resp.get("ok", False):
            logger.warning("%s: '%s %s' failed: %s", panel.name, command, params, resp.get("data"))
            return None
        if command == "hangupall" and hasattr(panel.client, "mark_idle"):
            panel.client.mark_idle()
        return resp

    async def _cmd(self, panel: Panel, command: str, params: str = "") -> bool:
        return await self._command(panel, command, params) is not None

    async def run(self) -> RingResult:
        try:
            return await self._run()
        finally:
            # also when cancelled from outside: leave no helper task behind
            self._cancel_retries()
            if self._hook_task and not self._hook_task.done():
                self._hook_task.cancel()

    async def _run(self) -> RingResult:
        loop = asyncio.get_running_loop()
        t_start = loop.time()
        active = [p for p in self.panels if p.uri]
        offline = [p.name for p in active if not p.client.connected]
        if offline:
            logger.error("Baresip instance(s) not reachable, skipping: %s", offline)
        active = [p for p in active if p.client.connected]
        if not active:
            logger.warning("No reachable panels configured. Nothing to ring.")
            self.state = "done"
            return RingResult(outcome="no_panels")

        # 1. tear down old sessions only where needed (G1 "show video" etc.)
        busy = [p for p in active if getattr(p.client, "maybe_busy", True)]
        if busy:
            logger.info("Clearing running session on %s", ", ".join(p.name for p in busy))
            await asyncio.gather(*(self._cmd(p, "hangupall") for p in busy))
            await asyncio.sleep(self.settle_delay)
        self._drain()

        # 2. dial all panels in parallel
        states = {p.name: "dialing" for p in active}
        dial_ok = await self._dial(active)
        setup_ms = int((loop.time() - t_start) * 1000)
        for p, ok in zip(active, dial_ok, strict=True):
            if not ok:
                states[p.name] = "closed"
        self.state = "ringing"
        logger.info("Ringing %s (dial sent after %d ms)", ", ".join(
            f"{p.name}={p.uri}" for p, ok in zip(active, dial_ok, strict=True) if ok) or "nobody", setup_ms)

        started = time.monotonic()
        deadline = loop.time() + self.ring_timeout
        answered: str | None = None
        answered_at = 0.0
        outcome = "timeout"
        by_name = {p.name: p for p in active}

        # 3. event loop
        while True:
            if all(s == "closed" for s in states.values()) and not self._retries:
                outcome = "answered" if answered else "rejected"
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                outcome = "answered" if answered else "timeout"
                if answered:
                    logger.info("Max talk time reached (%ss), hanging up.", self.max_talk)
                else:
                    logger.info("Nobody answered within %ss, hanging up.", self.ring_timeout)
                break
            try:
                instance, msg = await asyncio.wait_for(self.events.get(), remaining)
            except TimeoutError:
                continue

            if instance == RING_AGAIN:
                if answered is None:
                    if not msg.get("deferred") and not self.events.empty():
                        # handle what is already queued first - it may be a panel answering
                        self.events.put_nowait((RING_AGAIN, {"deferred": True}))
                        continue
                    await self._redial(active, states)
                    deadline = loop.time() + self.ring_timeout
                continue
            if instance == RETRY_DONE:
                name = msg["instance"]
                if not msg["ok"]:
                    if states[name] == "dialing":
                        states[name] = "closed"
                elif answered is not None and name != answered:
                    # another panel answered while this one was dialled again
                    await self._cmd(by_name[name], "hangupall")
                    states[name] = "closed"
                continue
            if instance not in states or msg.get("class") != "call":
                continue
            if msg.get("direction") not in (None, "outgoing"):
                continue  # incoming = G1 "show video" session, not ours
            if self._is_stale(instance, msg):
                continue  # an older call on this instance (e.g. hung up for ringing again)
            etype = msg.get("type", "")

            if etype in ("CALL_RINGING", "CALL_PROGRESS"):
                if states[instance] == "dialing":
                    states[instance] = "ringing"
                    logger.debug("%s ringing after %d ms", instance,
                                 int((loop.time() - t_start) * 1000))

            elif etype == "CALL_ESTABLISHED":
                if answered is None and states[instance] != "closed":
                    answered = instance
                    self.answered_by = instance
                    self.state = "talking"
                    answered_at = time.monotonic()
                    states[instance] = "established"
                    deadline = loop.time() + self.max_talk
                    logger.info("Call answered on %s.", instance)
                    self._cancel_retries()
                    others = [by_name[n] for n, s in states.items()
                              if n != instance and s != "closed"]
                    for o in others:
                        states[o.name] = "closed"
                    if self.on_answered:   # don't block event handling (talkback start ~0.3 s)
                        self._hook_task = asyncio.create_task(self._safe(self.on_answered(instance)))
                    if others:
                        await asyncio.gather(*(self._cmd(o, "hangupall") for o in others))

            elif etype == "CALL_CLOSED":
                reason = msg.get("param", "") or ""
                if (states[instance] == "dialing" and instance not in self._retried
                        and time.monotonic() - self._last_dial < EARLY_FAIL_SEC
                        and not SIP_ANSWER_RE.match(reason)):
                    # Failed locally before it could ring (e.g. a device briefly busy,
                    # "Unknown error -16"): one retry costs 0.3 s, a missed ring costs the
                    # visitor. A SIP answer of the panel (busy, decline) is respected.
                    # In the background: events of the other panel go on meanwhile.
                    self._retried.add(instance)
                    logger.warning("%s: call failed immediately (%s) - retrying once.", instance,
                                   reason or "no reason")
                    self._forget_call(instance)
                    self._retries[instance] = asyncio.create_task(self._retry(by_name[instance]))
                    continue
                if states[instance] != "closed":
                    logger.info("%s closed the call (%s).", instance, reason or "no reason")
                states[instance] = "closed"
                if instance == answered:
                    outcome = "answered"
                    break

        # 4. cleanup: hang up whatever is still up, stop talkback
        self.state = "closing"             # no more ringing again from here on
        self._cancel_retries()
        still_up = [by_name[n] for n, s in states.items() if s != "closed"]
        if self._hook_task and not self._hook_task.done():
            self._hook_task.cancel()       # talkback still starting: don't wait for Protect
        if self._hook_task:
            await asyncio.gather(self._hook_task, return_exceptions=True)
        jobs = [self._cmd(p, "hangupall") for p in still_up]
        if self.on_finished:
            jobs.append(self._safe(self.on_finished()))
        if jobs:
            await asyncio.gather(*jobs)

        self.state = "done"
        duration = time.monotonic() - (answered_at or started)
        return RingResult(outcome=outcome, answered_by=answered,
                          duration_sec=round(duration, 1), setup_ms=setup_ms,
                          states=dict(states), unresponsive=sorted(self.unresponsive),
                          rings=self.rings)

    async def _dial_one(self, panel: Panel) -> bool:
        resp = await self._command(panel, "dialdir", f"{panel.uri} {self.dial_params}")
        if resp is None:
            return False
        m = CALL_ID_RE.search(str(resp.get("data", "")))
        self._call_ids[panel.name] = m.group(1) if m else None
        return True

    async def _dial(self, panels: list[Panel]) -> list[bool]:
        ok = await asyncio.gather(*(self._dial_one(p) for p in panels))
        self._last_dial = time.monotonic()
        return list(ok)

    async def _retry(self, panel: Panel) -> None:
        await asyncio.sleep(EARLY_RETRY_DELAY)
        ok = self.state == "ringing" and await self._dial_one(panel)   # not if answered meanwhile
        self._retries.pop(panel.name, None)
        self.events.put_nowait((RETRY_DONE, {"instance": panel.name, "ok": ok}))

    def _cancel_retries(self) -> None:
        for task in self._retries.values():
            task.cancel()
        self._retries.clear()

    def _forget_call(self, instance: str) -> None:
        """The tracked call of this instance is over: its later events are stale."""
        cid = self._call_ids.pop(instance, None)
        if cid:
            self._old_ids.add(cid)

    def _is_stale(self, instance: str, msg: dict) -> bool:
        cid = msg.get("id")
        if not cid:
            return False
        if cid in self._old_ids:
            return True
        current = self._call_ids.get(instance)
        return current is not None and cid != current

    async def _redial(self, active: list[Panel], states: dict) -> None:
        """Hang up the ringing calls and dial every panel again (fresh ringtone)."""
        self.rings += 1
        self._queued_rings = max(0, self._queued_rings - 1)
        logger.info("Rung again at the door - ringing the panels again.")
        self._cancel_retries()
        for p in active:
            self._forget_call(p.name)      # late events of the old calls are ignored
        ringing = {p.name for p in active if states[p.name] != "closed"}
        await asyncio.gather(*(self._cmd(p, "hangupall") for p in active))
        # Give the panels a moment to end the old calls before they are called again.
        loop = asyncio.get_running_loop()
        end = loop.time() + RING_AGAIN_SETTLE
        while ringing and loop.time() < end:
            try:
                inst, msg = await asyncio.wait_for(self.events.get(), end - loop.time())
            except TimeoutError:
                break
            if msg.get("type") == "CALL_CLOSED" and msg.get("direction") in (None, "outgoing"):
                ringing.discard(inst)
        self._drain()
        self._retried.clear()              # the new calls may be retried once again
        for p, ok in zip(active, await self._dial(active), strict=True):
            states[p.name] = "dialing" if ok else "closed"

    @staticmethod
    async def _safe(coro) -> None:
        try:
            await coro
        except Exception:
            logger.exception("call hook failed")

    def _drain(self) -> None:
        while not self.events.empty():
            self.events.get_nowait()
