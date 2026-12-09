"""Tests for the event-driven ring sequence (call_manager.RingSession)."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from call_manager import Panel, RingSession  # noqa: E402


class FakeClient:
    def __init__(self, connected=True, fail_dial=False, busy=True):
        self.connected = connected
        self.fail_dial = fail_dial
        self.maybe_busy = busy
        self.commands = []

    def mark_idle(self):
        self.maybe_busy = False

    async def command(self, cmd, params=""):
        self.commands.append((cmd, params))
        if cmd in ("dial", "dialdir") and self.fail_dial:
            return {"response": True, "ok": False, "data": "dial failed"}
        return {"response": True, "ok": True, "data": ""}


def ev(etype, direction="outgoing", param=""):
    return {"event": True, "class": "call", "type": etype,
            "direction": direction, "param": param}


def make(ring=0.5, talk=0.6, g1=None, g2=None):
    c1, c2 = g1 or FakeClient(), g2 or FakeClient()
    panels = [Panel("g1", "sip:p1@10.0.0.1", c1), Panel("g2", "sip:p2@10.0.0.2", c2)]
    s = RingSession(panels, ring, talk, settle_delay=0)
    return s, c1, c2


async def feed(session, items, delay=0.05):
    for inst, msg in items:
        await asyncio.sleep(delay)
        session.push_event(inst, msg)


@pytest.mark.asyncio
async def test_nobody_answers_times_out_and_hangs_up_both():
    s, c1, c2 = make(ring=0.3)
    r = await s.run()
    assert r.outcome == "timeout"
    assert r.answered_by is None
    for c, uri in ((c1, "sip:p1@10.0.0.1"), (c2, "sip:p2@10.0.0.2")):
        assert c.commands[0] == ("hangupall", "")
        assert ("dialdir", f"{uri} audio=sendrecv video=sendonly") in c.commands
        assert c.commands[-1] == ("hangupall", "")


@pytest.mark.asyncio
async def test_answer_on_g2_stops_g1_and_ends_when_g2_hangs_up():
    s, c1, c2 = make(ring=2, talk=5)
    feeder = asyncio.create_task(feed(s, [
        ("g1", ev("CALL_RINGING")), ("g2", ev("CALL_RINGING")),
        ("g2", ev("CALL_ESTABLISHED")),
        ("g1", ev("CALL_CLOSED", param="terminated")),   # caused by our hangup
        ("g2", ev("CALL_CLOSED", param="Connection reset by peer")),
    ]))
    r = await s.run()
    await feeder
    assert r.outcome == "answered"
    assert r.answered_by == "g2"
    # g1 got hung up right after g2 answered
    assert c1.commands.count(("hangupall", "")) == 2
    # g2 hung up itself -> no extra hangup at the end
    assert c2.commands.count(("hangupall", "")) == 1


@pytest.mark.asyncio
async def test_answered_call_is_limited_by_max_talk():
    s, c1, c2 = make(ring=2, talk=0.3)
    feeder = asyncio.create_task(feed(s, [("g1", ev("CALL_ESTABLISHED"))]))
    r = await s.run()
    await feeder
    assert r.outcome == "answered"
    assert r.answered_by == "g1"
    assert c1.commands[-1] == ("hangupall", "")
    assert 0.2 <= r.duration_sec <= 1.0


@pytest.mark.asyncio
async def test_all_panels_reject_finishes_early():
    s, c1, c2 = make(ring=5)
    feeder = asyncio.create_task(feed(s, [
        ("g1", ev("CALL_CLOSED", param="603 Decline")),
        ("g2", ev("CALL_CLOSED", param="486 Busy Here")),
    ]))
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    r = await s.run()
    await feeder
    assert r.outcome == "rejected"
    assert loop.time() - t0 < 1.0
    assert c1.commands.count(("dialdir", "sip:p1@10.0.0.1 audio=sendrecv video=sendonly")) == 1


@pytest.mark.asyncio
async def test_local_failure_right_after_dialing_is_retried_once():
    s, c1, c2 = make(ring=0.6)
    feeder = asyncio.create_task(feed(s, [
        ("g1", ev("CALL_CLOSED", param="Unknown error -16")),   # e.g. camera device busy
    ]))
    r = await s.run()
    await feeder
    dial = ("dialdir", "sip:p1@10.0.0.1 audio=sendrecv video=sendonly")
    assert c1.commands.count(dial) == 2
    assert c2.commands.count(("dialdir", "sip:p2@10.0.0.2 audio=sendrecv video=sendonly")) == 1
    assert r.outcome == "timeout"                    # g1 rang (again) instead of being lost


@pytest.mark.asyncio
async def test_second_local_failure_is_not_retried():
    s, c1, c2 = make(ring=1.5)
    feeder = asyncio.create_task(feed(s, [
        ("g1", ev("CALL_CLOSED", param="Unknown error -16")),
        ("g1", ev("CALL_CLOSED", param="Unknown error -16")),
    ], delay=0.4))
    r = await s.run()
    await feeder
    assert c1.commands.count(("dialdir", "sip:p1@10.0.0.1 audio=sendrecv video=sendonly")) == 2
    assert r.states["g1"] == "closed"


@pytest.mark.asyncio
async def test_incoming_show_video_events_are_ignored():
    s, c1, c2 = make(ring=0.4)
    feeder = asyncio.create_task(feed(s, [
        ("g1", ev("CALL_ESTABLISHED", direction="incoming")),
        ("g1", ev("CALL_CLOSED", direction="incoming")),
    ]))
    r = await s.run()
    await feeder
    assert r.outcome == "timeout"
    assert r.answered_by is None


@pytest.mark.asyncio
async def test_idle_instances_dial_immediately_without_hangup():
    s, c1, c2 = make(ring=0.2, g1=FakeClient(busy=False), g2=FakeClient(busy=False))
    r = await s.run()
    assert c1.commands[0][0] == "dialdir" and c2.commands[0][0] == "dialdir"
    assert r.setup_ms < 50


@pytest.mark.asyncio
async def test_only_busy_instance_is_cleared_first():
    s, c1, c2 = make(ring=0.2, g1=FakeClient(busy=True), g2=FakeClient(busy=False))
    await s.run()
    assert c1.commands[0] == ("hangupall", "")
    assert c2.commands[0][0] == "dialdir"


@pytest.mark.asyncio
async def test_state_property_follows_call():
    s, c1, c2 = make(ring=2, talk=5)
    seen = []

    async def watch():
        for _ in range(40):
            seen.append(s.state)
            await asyncio.sleep(0.02)

    w = asyncio.create_task(watch())
    feeder = asyncio.create_task(feed(s, [("g1", ev("CALL_ESTABLISHED")),
                                          ("g1", ev("CALL_CLOSED"))], delay=0.2))
    await s.run()
    await feeder
    await w
    assert "ringing" in seen and "talking" in seen and s.state == "done"
    assert s.answered_by == "g1"


@pytest.mark.asyncio
async def test_offline_instance_is_skipped():
    s, c1, c2 = make(ring=0.2, g2=FakeClient(connected=False))
    r = await s.run()
    assert r.outcome == "timeout"
    assert c2.commands == []
    assert ("dialdir", "sip:p1@10.0.0.1 audio=sendrecv video=sendonly") in c1.commands


@pytest.mark.asyncio
async def test_no_reachable_panels():
    s, c1, c2 = make(g1=FakeClient(connected=False), g2=FakeClient(connected=False))
    r = await s.run()
    assert r.outcome == "no_panels"


@pytest.mark.asyncio
async def test_failed_dial_counts_as_closed():
    s, c1, c2 = make(ring=5, g1=FakeClient(fail_dial=True), g2=FakeClient(fail_dial=True))
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    r = await s.run()
    assert r.outcome == "rejected"
    assert loop.time() - t0 < 0.5


@pytest.mark.asyncio
async def test_empty_uri_panel_not_dialed():
    c1, c2 = FakeClient(), FakeClient()
    s = RingSession([Panel("g1", "sip:p1@10.0.0.1", c1), Panel("g2", "", c2)],
                    0.2, 1, settle_delay=0)
    await s.run()
    assert c2.commands == []


@pytest.mark.asyncio
async def test_hooks_answered_and_finished():
    calls = []

    async def answered(inst):
        await asyncio.sleep(0.1)          # slow hook must not block event handling
        calls.append(("answered", inst))

    async def finished():
        calls.append(("finished",))

    c1, c2 = FakeClient(), FakeClient()
    s = RingSession([Panel("g1", "sip:a@1", c1), Panel("g2", "sip:b@2", c2)], 2, 5,
                    settle_delay=0, on_answered=answered, on_finished=finished)
    feeder = asyncio.create_task(feed(s, [("g2", ev("CALL_ESTABLISHED")),
                                          ("g2", ev("CALL_CLOSED"))], delay=0.2))
    r = await s.run()
    await feeder
    assert r.answered_by == "g2"
    assert calls == [("answered", "g2"), ("finished",)]


@pytest.mark.asyncio
async def test_talkback_still_starting_is_cancelled_when_the_call_ends():
    """Hanging up must not wait for a slow Protect answer (talkback start)."""
    calls = []

    async def answered(inst):
        await asyncio.sleep(5)            # Protect does not answer
        calls.append(("answered", inst))

    async def finished():
        calls.append(("finished",))

    s = RingSession([Panel("g1", "sip:a@1", FakeClient())], 2, 5,
                    settle_delay=0, on_answered=answered, on_finished=finished)
    feeder = asyncio.create_task(feed(s, [("g1", ev("CALL_ESTABLISHED")),
                                          ("g1", ev("CALL_CLOSED"))], delay=0.05))
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    r = await s.run()
    await feeder
    assert r.outcome == "answered" and loop.time() - t0 < 1.0
    assert calls == [("finished",)]


@pytest.mark.asyncio
async def test_finished_hook_runs_on_timeout_too():
    calls = []

    async def finished():
        calls.append("finished")

    s = RingSession([Panel("g1", "sip:a@1", FakeClient())], 0.1, 1, settle_delay=0,
                    on_finished=finished)
    await s.run()
    assert calls == ["finished"]


@pytest.mark.asyncio
async def test_video_only_towards_the_panel():
    c1 = FakeClient()
    await RingSession([Panel("g1", "sip:a@1", c1)], 0.1, 1, settle_delay=0).run()
    assert ("dialdir", "sip:a@1 audio=sendrecv video=sendonly") in c1.commands


@pytest.mark.asyncio
async def test_rings_as_audio_call_without_camera_picture():
    c1 = FakeClient()
    await RingSession([Panel("g1", "sip:a@1", c1)], 0.1, 1, settle_delay=0, with_video=False).run()
    assert ("dialdir", "sip:a@1 audio=sendrecv video=inactive") in c1.commands


@pytest.mark.asyncio
async def test_silent_baresip_is_reported_as_unresponsive():
    """Connected but not answering (hanging baresip) is reported so the app can restart it;
    a plain connection error is not."""
    class Silent(FakeClient):
        async def command(self, cmd, params=""):
            if cmd == "hangupall":
                raise TimeoutError
            return await super().command(cmd, params)

    class Gone(FakeClient):
        async def command(self, cmd, params=""):
            raise ConnectionError("not connected")

    r = await RingSession([Panel("g1", "sip:a@1", Silent(busy=False)),
                           Panel("g2", "sip:b@2", Gone(busy=False))], 0.1, 1, settle_delay=0).run()
    assert r.unresponsive == ["g1"]


# ---------------------------------------------------------------- ringing again
@pytest.mark.asyncio
async def test_second_press_rings_the_panels_again(monkeypatch):
    import call_manager
    monkeypatch.setattr(call_manager, "RING_AGAIN_MIN_SEC", 0.2)
    s, c1, c2 = make(ring=0.6, talk=1)

    async def visitor():
        await feed(s, [("g1", ev("CALL_RINGING")), ("g2", ev("CALL_RINGING"))])
        await asyncio.sleep(0.3)
        assert s.ring_again() is True
        assert s.ring_again() is False                    # hammering the button
        # the old calls close because of our hangup ...
        await feed(s, [("g1", ev("CALL_CLOSED", param="terminated")),
                       ("g2", ev("CALL_CLOSED", param="terminated"))], delay=0.02)
        # ... the new ones ring and g1 answers
        await feed(s, [("g1", ev("CALL_RINGING")), ("g2", ev("CALL_RINGING")),
                       ("g1", ev("CALL_ESTABLISHED"))])
        assert s.ring_again() is False                    # conversation running
        await feed(s, [("g1", ev("CALL_CLOSED", param="Connection reset by peer"))])

    t = asyncio.create_task(visitor())
    r = await s.run()
    await t
    assert r.outcome == "answered" and r.answered_by == "g1" and r.rings == 2
    for c, uri in ((c1, "sip:p1@10.0.0.1"), (c2, "sip:p2@10.0.0.2")):
        assert c.commands.count(("dialdir", f"{uri} audio=sendrecv video=sendonly")) == 2


@pytest.mark.asyncio
async def test_ringing_again_restarts_the_ring_timeout(monkeypatch):
    import call_manager
    monkeypatch.setattr(call_manager, "RING_AGAIN_MIN_SEC", 0.1)
    monkeypatch.setattr(call_manager, "RING_AGAIN_SETTLE", 0.05)   # fake panels send no CALL_CLOSED
    s, _, _ = make(ring=0.5)
    loop = asyncio.get_running_loop()
    t0 = loop.time()

    async def press():
        await asyncio.sleep(0.4)
        assert s.ring_again()

    t = asyncio.create_task(press())
    r = await s.run()
    await t
    assert r.outcome == "timeout" and r.rings == 2
    assert loop.time() - t0 >= 0.85                        # 0.4 s + a fresh 0.5 s


@pytest.mark.asyncio
async def test_no_ring_again_before_the_panels_ring():
    s, _, _ = make()
    assert s.ring_again() is False                         # state "starting"


@pytest.mark.asyncio
async def test_ringing_again_is_capped(monkeypatch):
    import call_manager
    monkeypatch.setattr(call_manager, "RING_AGAIN_MIN_SEC", 0.05)
    monkeypatch.setattr(call_manager, "RING_AGAIN_SETTLE", 0.01)
    monkeypatch.setattr(call_manager, "MAX_RINGS", 3)
    s, _, _ = make(ring=0.4)
    accepted = []

    async def prankster():
        await asyncio.sleep(0.1)
        for _ in range(6):
            accepted.append(s.ring_again())
            await asyncio.sleep(0.1)

    t = asyncio.create_task(prankster())
    r = await s.run()
    await t
    assert r.rings == 3 and accepted.count(True) == 2


def test_safety_limit_never_cuts_a_full_session():
    from call_manager import MAX_RINGS, session_time_limit
    ring, talk = 30, 180
    # every possible ring (re-rings restart the ring timeout) plus a full conversation
    assert session_time_limit(ring, talk) > MAX_RINGS * ring + talk


# ---------------------------------------------------------------- call ids (external review)
class IdClient(FakeClient):
    """Answers 'dialdir' like baresip: 'call id: <id>'."""
    _n = 0

    def __init__(self, name, **kw):
        super().__init__(**kw)
        self.name, self.ids = name, []

    async def command(self, cmd, params=""):
        resp = await super().command(cmd, params)
        if cmd == "dialdir" and resp["ok"]:
            IdClient._n += 1
            self.ids.append(f"{self.name}-{IdClient._n}")
            resp = dict(resp, data=f"call uri: x\ncall id: {self.ids[-1]}\n")
        return resp


def evid(etype, cid, param=""):
    return dict(ev(etype, param=param), id=cid)


@pytest.mark.asyncio
async def test_late_close_of_the_old_call_does_not_end_the_new_ring(monkeypatch):
    import call_manager
    monkeypatch.setattr(call_manager, "RING_AGAIN_MIN_SEC", 0.05)
    monkeypatch.setattr(call_manager, "RING_AGAIN_SETTLE", 0.05)   # the old close comes later
    c1 = IdClient("g1")
    s = RingSession([Panel("g1", "sip:a@1", c1)], 0.8, 2, settle_delay=0)

    async def visitor():
        await asyncio.sleep(0.1)
        s.push_event("g1", evid("CALL_RINGING", c1.ids[0]))
        await asyncio.sleep(0.1)
        assert s.ring_again()
        await asyncio.sleep(0.2)                               # new call is dialled by now
        s.push_event("g1", evid("CALL_CLOSED", c1.ids[0], "487 Request Terminated"))  # late, old call
        await asyncio.sleep(0.1)
        s.push_event("g1", evid("CALL_ESTABLISHED", c1.ids[1]))
        await asyncio.sleep(0.1)
        s.push_event("g1", evid("CALL_CLOSED", c1.ids[1], "bye"))

    t = asyncio.create_task(visitor())
    r = await s.run()
    await t
    assert r.outcome == "answered" and r.answered_by == "g1" and r.rings == 2


@pytest.mark.asyncio
async def test_answer_queued_before_ringing_again_wins():
    c1 = IdClient("g1")
    s = RingSession([Panel("g1", "sip:a@1", c1)], 2, 0.3, settle_delay=0)

    async def visitor():
        await asyncio.sleep(0.1)
        s._last_dial = 0                                       # allow ringing again now
        assert s.ring_again()                                  # the visitor rings again ...
        s.push_event("g1", evid("CALL_ESTABLISHED", c1.ids[0]))   # ... as the panel answers

    t = asyncio.create_task(visitor())
    r = await s.run()
    await t
    assert r.outcome == "answered" and r.rings == 1
    assert sum(1 for c in c1.commands if c[0] == "dialdir") == 1   # answered call kept


@pytest.mark.asyncio
async def test_no_ringing_again_while_hanging_up():
    seen = []

    async def finished():                    # runs while the session is hanging up
        s._last_dial = 0
        seen.append((s.state, s.ring_again()))

    s = RingSession([Panel("g1", "sip:a@1", FakeClient())], 0.2, 1, settle_delay=0,
                    on_finished=finished)
    await s.run()
    assert seen == [("closing", False)]
    assert s.events.empty()                  # no re-ring left behind unread


@pytest.mark.asyncio
async def test_early_retry_does_not_ring_a_panel_after_the_other_answered(monkeypatch):
    import call_manager
    monkeypatch.setattr(call_manager, "EARLY_RETRY_DELAY", 0.2)
    s, c1, c2 = make(ring=2, talk=0.3)
    feeder = asyncio.create_task(feed(s, [
        ("g1", ev("CALL_CLOSED", param="Unknown error -16")),   # g1 retry scheduled ...
        ("g2", ev("CALL_ESTABLISHED")),                          # ... g2 answers meanwhile
    ], delay=0.05))
    r = await s.run()
    await feeder
    assert r.answered_by == "g2"
    assert c1.commands.count(("dialdir", "sip:p1@10.0.0.1 audio=sendrecv video=sendonly")) == 1


@pytest.mark.asyncio
async def test_early_failure_is_retried_again_after_ringing_again(monkeypatch):
    import call_manager
    monkeypatch.setattr(call_manager, "RING_AGAIN_MIN_SEC", 0.05)
    monkeypatch.setattr(call_manager, "RING_AGAIN_SETTLE", 0.01)
    monkeypatch.setattr(call_manager, "EARLY_RETRY_DELAY", 0.01)
    s, c1, _ = make(ring=0.6)

    async def visitor():
        await feed(s, [("g1", ev("CALL_CLOSED", param="Unknown error -16"))])
        await asyncio.sleep(0.15)
        assert s.ring_again()
        await asyncio.sleep(0.1)
        s.push_event("g1", ev("CALL_CLOSED", param="Unknown error -16"))

    t = asyncio.create_task(visitor())
    await s.run()
    await t
    # 1st dial, its retry, the re-ring dial and its retry
    assert c1.commands.count(("dialdir", "sip:p1@10.0.0.1 audio=sendrecv video=sendonly")) == 4
