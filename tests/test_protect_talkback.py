"""Tests for the Protect API client, the ring event stream and talkback."""
import asyncio
import itertools
import json
import logging
import os
import re
import socket
import sys

import httpx
import pytest
from websockets.asyncio.server import serve

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import protect_api
from protect_api import (
    ProtectClient,
    ProtectError,
    RingListener,
    TalkbackBusy,
    TalkbackSession,
    normalize_rtsp_url,
)
from talkback import Talkback, alsa_capture_device, build_output_args

CAM = "0123456789abcdef01234567"   # made-up id in the format Protect uses


def mock_protect(handler):
    return ProtectClient("192.168.30.1", "testkey123", transport=httpx.MockTransport(handler))


# ------------------------------------------------------------------ REST
class TestProtectClient:
    @pytest.mark.asyncio
    async def test_list_cameras_and_auth_header(self):
        seen = {}

        def h(req: httpx.Request):
            seen["key"] = req.headers.get("x-api-key")
            seen["path"] = req.url.path
            return httpx.Response(200, json=[
                {"id": CAM, "name": "G6 Entry", "state": "CONNECTED", "hasPackageCamera": True,
                 "featureFlags": {"hasSpeaker": True, "hasMic": True}},
                {"id": "aaaaaaaaaaaa", "name": "Garden", "featureFlags": {"hasSpeaker": False}}])
        c = mock_protect(h)
        cams = await c.list_cameras()
        await c.close()
        assert seen == {"key": "testkey123", "path": "/proxy/protect/integration/v1/cameras"}
        assert cams[0]["hasSpeaker"] and not cams[1]["hasSpeaker"]

    @pytest.mark.asyncio
    async def test_bad_key(self):
        c = mock_protect(lambda r: httpx.Response(401))
        with pytest.raises(ProtectError, match="API key"):
            await c.list_cameras()
        await c.close()

    @pytest.mark.asyncio
    async def test_rtsp_existing_low_stream(self):
        c = mock_protect(lambda r: httpx.Response(200, json={
            "high": None, "medium": None, "low": "rtsps://192.168.30.1:7441/AbC?enableSrtp",
            "package": None}))
        assert await c.get_rtsp_url(CAM) == "rtsp://192.168.30.1:7447/AbC"
        await c.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("link", ["http://10.0.0.9/x", "file:///data/config.env",
                                      "rtsp://10.0.0.1:7447/a -f lavfi", 42])
    async def test_rtsp_link_must_be_a_camera_stream(self, link):
        c = mock_protect(lambda r: httpx.Response(200, json={"low": link}))
        with pytest.raises(ProtectError, match="unexpected"):
            await c.get_rtsp_url(CAM)
        await c.close()

    @pytest.mark.asyncio
    async def test_rtsp_created_when_missing(self):
        calls = []

        def h(req):
            calls.append((req.method, json.loads(req.content) if req.content else None))
            if req.method == "GET":
                return httpx.Response(200, json={"high": None, "medium": None, "low": None})
            return httpx.Response(200, json={"low": "rtsps://192.168.30.1:7441/New?enableSrtp"})
        c = mock_protect(h)
        assert await c.get_rtsp_url(CAM) == "rtsp://192.168.30.1:7447/New"
        assert calls == [("GET", None), ("POST", {"qualities": ["low"]})]
        await c.close()

    @pytest.mark.asyncio
    async def test_talkback_session_and_busy(self):
        c = mock_protect(lambda r: httpx.Response(200, json={
            "url": "rtp://192.168.30.50:7004", "codec": "opus", "samplingRate": 24000,
            "bitsPerSample": 16}))
        s = await c.create_talkback(CAM)
        assert (s.url, s.codec, s.sampling_rate) == ("rtp://192.168.30.50:7004", "opus", 24000)
        await c.close()
        c = mock_protect(lambda r: httpx.Response(409))
        with pytest.raises(TalkbackBusy):
            await c.create_talkback(CAM)
        await c.close()

    @pytest.mark.asyncio
    async def test_html_answer_gives_clear_error(self):
        c = mock_protect(lambda r: httpx.Response(200, text="<html>login</html>",
                                                  headers={"content-type": "text/html"}))
        with pytest.raises(ProtectError, match="not JSON"):
            await c.list_cameras()
        await c.close()

    @pytest.mark.asyncio
    async def test_unreachable(self):
        def h(req):
            raise httpx.ConnectError("refused")
        c = mock_protect(h)
        with pytest.raises(ProtectError, match="not reachable"):
            await c.list_cameras()
        await c.close()

    @pytest.mark.asyncio
    async def test_closed_client_gives_protect_error(self):
        # a config change closed the client while a request was on its way
        c = mock_protect(lambda r: httpx.Response(200, json=[]))
        await c.close()
        with pytest.raises(ProtectError, match="closed"):
            await c.list_cameras()

    @pytest.mark.asyncio
    async def test_invalid_url_gives_protect_error(self):
        c = mock_protect(lambda r: httpx.Response(200, json={}))
        with pytest.raises(ProtectError, match="InvalidURL"):
            await c.get_rtsp_url("bad\x00id")
        await c.close()

    @pytest.mark.asyncio
    async def test_cancellation_is_not_turned_into_protect_error(self):
        def h(req):
            raise asyncio.CancelledError()
        c = mock_protect(h)
        with pytest.raises(asyncio.CancelledError):
            await c.list_cameras()
        await c.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [201, 203])
    async def test_any_2xx_is_success(self, status):
        def h(req):
            path = req.url.path
            if path.endswith("/cameras"):
                return httpx.Response(status, json=[{"id": CAM, "name": "G6"}])
            if path.endswith("/rtsps-stream"):
                if req.method == "GET":
                    return httpx.Response(status, json={"low": None})
                return httpx.Response(status, json={"low": "rtsps://10.0.0.1:7441/N"})
            return httpx.Response(status, json={"url": "rtp://10.0.0.5:7004", "codec": "opus",
                                                "samplingRate": 24000})
        c = mock_protect(h)
        assert (await c.list_cameras())[0]["id"] == CAM
        assert await c.get_rtsp_url(CAM) == "rtsp://10.0.0.1:7447/N"
        assert (await c.create_talkback(CAM)).sampling_rate == 24000
        await c.close()

    @pytest.mark.asyncio
    async def test_existing_stream_on_201_is_not_recreated(self):
        methods = []

        def h(req):
            methods.append(req.method)
            return httpx.Response(201, json={"low": "rtsps://10.0.0.1:7441/Old"})
        c = mock_protect(h)
        assert await c.get_rtsp_url(CAM) == "rtsp://10.0.0.1:7447/Old"
        assert methods == ["GET"]
        await c.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fmt", [{"samplingRate": "fast"}, {"samplingRate": [24000]},
                                     {"samplingRate": 24000, "bitsPerSample": "x16"},
                                     {"samplingRate": 24000, "bitsPerSample": {"b": 16}}])
    async def test_talkback_bad_audio_format(self, fmt):
        c = mock_protect(lambda r: httpx.Response(200, json={
            "url": "rtp://10.0.0.5:7004", "codec": "opus", **fmt}))
        with pytest.raises(ProtectError, match="audio format"):
            await c.create_talkback(CAM)
        await c.close()


@pytest.mark.parametrize("src,expected", [
    ("rtsps://192.168.30.1:7441/AbC?enableSrtp", "rtsp://192.168.30.1:7447/AbC"),
    ("rtsps://192.168.30.1/AbC", "rtsp://192.168.30.1:7447/AbC"),
    ("rtsp://192.168.30.1:7447/AbC", "rtsp://192.168.30.1:7447/AbC"),
    ("rtsps://cam.local:8443/x", "rtsps://cam.local:8443/x"),
    # IPv6 literals keep their brackets
    ("rtsps://[fe80::1]:7441/AbC?enableSrtp", "rtsp://[fe80::1]:7447/AbC"),
    ("rtsps://[::1]/x", "rtsp://[::1]:7447/x"),
    ("rtsps://u:p@[2001:db8::5]:7441/x", "rtsp://u:p@[2001:db8::5]:7447/x"),
    # malformed port: left alone instead of raising ValueError
    ("rtsps://cam.local:abc/x", "rtsps://cam.local:abc/x"),
])
def test_normalize_rtsp(src, expected):
    assert normalize_rtsp_url(src) == expected


# ------------------------------------------------------------------ ring events
def ring_msg(event_id, device=CAM, typ="add", etype="ring"):
    return json.dumps({"type": typ, "item": {"id": event_id, "modelKey": "event", "type": etype,
                                             "start": 1, "end": None, "device": device}})


class TestRingListener:
    def test_filter(self):
        rl = RingListener("h", "k", CAM, on_ring=None)
        assert rl.is_ring(json.loads(ring_msg("e1")))
        assert not rl.is_ring(json.loads(ring_msg("e1")))                 # duplicate id
        assert not rl.is_ring(json.loads(ring_msg("e2", typ="update")))   # end of event
        assert not rl.is_ring(json.loads(ring_msg("e3", etype="motion")))
        assert not rl.is_ring(json.loads(ring_msg("e4", device="othercam")))

    @pytest.mark.parametrize("item", ["ring", ["ring"], 5, None])
    def test_filter_ignores_non_dict_item(self, item):
        rl = RingListener("h", "k", CAM, on_ring=None)
        assert not rl.is_ring({"type": "add", "item": item})

    @pytest.mark.asyncio
    async def test_websocket_end_to_end_with_reconnect(self, monkeypatch):
        rings, headers = [], []
        conns = 0

        async def handler(ws):
            nonlocal conns
            conns += 1
            headers.append(ws.request.headers.get("X-API-Key"))
            await ws.send(ring_msg(f"ev{conns}", etype="motion"))
            await ws.send(ring_msg(f"ev{conns}"))
            if conns == 1:
                await ws.close()            # simulate console restart
                return
            await ws.wait_closed()          # until the listener stops

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]

            async def on_ring(item):
                rings.append(item["id"])

            monkeypatch.setattr(protect_api, "RECONNECT_MIN_SEC", 0.1)
            rl = RingListener(f"127.0.0.1:{port}", "secret", CAM, on_ring, scheme="ws")
            # RingListener builds .../proxy/protect/integration/v1/subscribe/events - any path is ok
            rl.start()
            for _ in range(100):
                if len(rings) >= 2:
                    break
                await asyncio.sleep(0.05)
            assert rl.connected
            await rl.stop()
        assert rings == ["ev1", "ev2"]
        assert headers[0] == "secret"

    @staticmethod
    async def _accept_and_close(times, n):
        """Console that accepts the event stream and closes it cleanly at once."""
        async def handler(ws):
            times.append(asyncio.get_running_loop().time())

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            rl = RingListener(f"127.0.0.1:{port}", "k", CAM, on_ring=None, scheme="ws")
            rl.start()
            for _ in range(200):
                if len(times) >= n:
                    break
                await asyncio.sleep(0.01)
            # let the client see the close of the last connection too, before stopping
            # (otherwise the stop can land inside it and last_error is still empty)
            for _ in range(100):
                if not rl.connected and rl.last_error:
                    break
                await asyncio.sleep(0.01)
            await rl.stop()
        return rl

    @pytest.mark.asyncio
    async def test_clean_close_is_logged_and_backs_off(self, monkeypatch, caplog):
        monkeypatch.setattr(protect_api, "RECONNECT_MIN_SEC", 0.02)
        monkeypatch.setattr(protect_api, "RECONNECT_MAX_SEC", 0.16)
        caplog.set_level(logging.INFO, logger="gira-bridge.protect")
        times = []
        rl = await self._accept_and_close(times, 5)
        gaps = [b - a for a, b in itertools.pairwise(times)]
        # 0.02, 0.04, 0.08, 0.16 s - not RECONNECT_MIN_SEC forever
        assert len(gaps) >= 4 and gaps[3] >= 0.15, gaps
        assert any("closed by the console" in r.getMessage() for r in caplog.records)
        assert rl.last_error

    @pytest.mark.asyncio
    async def test_stable_connection_resets_backoff(self, monkeypatch, caplog):
        monkeypatch.setattr(protect_api, "RECONNECT_MIN_SEC", 0.02)
        monkeypatch.setattr(protect_api, "STABLE_CONNECTION_SEC", 0.0)   # every connection "held"
        caplog.set_level(logging.INFO, logger="gira-bridge.protect")
        await self._accept_and_close([], 4)
        delays = [float(m.group(1)) for r in caplog.records
                  if (m := re.search(r"reconnecting in ([\d.]+) s", r.getMessage()))]
        assert len(delays) >= 3 and set(delays) == {0.02}


# ------------------------------------------------------------------ talkback
def test_output_args_opus():
    args = build_output_args(TalkbackSession("rtp://10.0.0.5:7004", "opus", 24000), 3)
    assert args[-3:] == ["-f", "rtp", "rtp://10.0.0.5:7004"]
    assert "libopus" in args and "24000" in args
    af = args[args.index("-af") + 1]
    # float processing, then volume, then the limiter (no clipping with a loud panel mic)
    assert af.index("aformat=sample_fmts=flt") < af.index("highpass") < af.index("volume=+3.0dB") \
        < af.index("alimiter")


def test_loud_panel_microphone_does_not_clip():
    """A near-full-scale square wave (a G1 mic close to the mouth) through the real
    talkback filter chain: no FFmpeg clipping warnings."""
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    args = build_output_args(TalkbackSession("rtp://127.0.0.1:9", "opus", 24000), 0)
    af = args[args.index("-af") + 1]
    loud = "aevalsrc=0.98*sgn(sin(2*PI*300*t)):s=8000"
    r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning", "-f", "lavfi",
                        "-i", loud, "-t", "1", "-af", af, "-ac", "1", "-ar", "24000",
                        "-c:a", "libopus", "-f", "null", "-"], capture_output=True, text=True)
    assert r.returncode == 0
    assert "clipping" not in r.stderr


@pytest.mark.asyncio
async def test_ffmpeg_log_noise_is_filtered(caplog):
    tb = Talkback()

    class Proc:
        def __init__(self, lines):
            self.stderr = self._gen(lines)

        @staticmethod
        async def _gen(lines):
            for line in lines:
                yield (line + "\n").encode()

        async def wait(self):
            return 0

    lines = (["[aist#0:0/pcm_s16le @ 0x1] Guessed Channel Layout: mono",
              "    Last message repeated 1 times"]
             + [f"[x @ 0x2] problem {i}" for i in range(25)])
    with caplog.at_level("DEBUG", logger="gira-bridge.talkback"):
        await tb._pump_log(Proc(lines))
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert not any("Guessed" in w or "repeated" in w for w in warnings)
    assert len(warnings) == 11 and "suppressed" in warnings[-1]


def test_output_args_odd_opus_rate_and_aac():
    args = build_output_args(TalkbackSession("rtp://10.0.0.5:7004", "opus", 22050), 0)
    assert "24000" in args
    args = build_output_args(TalkbackSession("udp://10.0.0.5:7004", "aac", 22050), 0)
    assert args[-3:] == ["-f", "adts", "udp://10.0.0.5:7004"]


@pytest.mark.parametrize("url,codec", [("rtp://10.0.0.5:7004;rm -rf", "opus"),
                                       ("http://x:1", "opus"), ("rtp://10.0.0.5:7004", "vorbis")])
def test_output_args_rejected(url, codec):
    with pytest.raises(ProtectError):
        build_output_args(TalkbackSession(url, codec, 24000), 0)


def test_alsa_devices():
    assert alsa_capture_device("g1") == "plughw:Loopback,1,1"
    assert alsa_capture_device("g2") == "plughw:Loopback,1,2"


class FakeTalkbackClient:
    configured = True

    def __init__(self, url, busy_times=0):
        self.url, self.busy_times, self.calls = url, busy_times, 0

    async def create_talkback(self, cam):
        self.calls += 1
        if self.calls <= self.busy_times:
            raise TalkbackBusy("busy")
        return TalkbackSession(self.url, "opus", 24000)


def _udp_listener():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    s.setblocking(False)
    return s


@pytest.mark.asyncio
async def test_talkback_streams_opus_rtp_to_session_url(monkeypatch):
    """Real FFmpeg: test source -> Opus RTP -> local UDP 'camera'."""
    sock = _udp_listener()
    port = sock.getsockname()[1]
    tb = Talkback()
    client = FakeTalkbackClient(f"rtp://127.0.0.1:{port}", busy_times=1)
    import talkback as tbmod
    orig = asyncio.sleep

    async def fast_sleep(t):
        await orig(min(t, 0.01))
    # skip the 1 s busy back-off. tbmod.asyncio is the global asyncio module, so the
    # patch is limited to the start() call and undone right after it (also on failure).
    with monkeypatch.context() as m:
        m.setattr(tbmod.asyncio, "sleep", fast_sleep)
        ok = await tb.start("g2", client, CAM, 0.0, input_args=[
            "-re", "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=8000"])
    assert asyncio.sleep is orig
    assert ok and tb.state == "active" and tb.panel == "g2" and client.calls == 2
    packets = []
    for _ in range(60):
        await asyncio.sleep(0.05)
        try:
            while True:
                packets.append(sock.recv(2048))
        except BlockingIOError:
            pass
        if len(packets) >= 20:
            break
    await tb.stop()
    sock.close()
    assert tb.state == "idle"
    assert len(packets) >= 20, f"only {len(packets)} RTP packets"
    p = packets[5]
    assert p[0] >> 6 == 2                      # RTP version 2
    assert 96 <= (p[1] & 0x7F) <= 127          # dynamic payload type (Opus)


@pytest.mark.asyncio
async def test_talkback_off_without_api():
    tb = Talkback()
    assert await tb.start("g1", None, CAM) is False
    assert tb.state == "off"


@pytest.mark.asyncio
async def test_test_tone_finishes():
    sock = _udp_listener()
    tb = Talkback()
    client = FakeTalkbackClient(f"rtp://127.0.0.1:{sock.getsockname()[1]}")
    ok = await tb.test_tone(client, CAM, seconds=0.5)
    n = 0
    try:
        while True:
            sock.recv(2048)
            n += 1
    except BlockingIOError:
        pass
    sock.close()
    assert ok and n >= 10 and tb.state == "idle"


@pytest.mark.asyncio
async def test_stop_for_another_panel_keeps_the_session():
    sock = _udp_listener()
    tb = Talkback()
    client = FakeTalkbackClient(f"rtp://127.0.0.1:{sock.getsockname()[1]}")
    assert await tb.start("g2", client, CAM, 0.0, input_args=[
        "-re", "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=8000"])
    await tb.stop("g1")                     # late stop of an older g1 session
    assert tb.state == "active" and tb.panel == "g2"
    await tb.stop("g2")
    sock.close()
    assert tb.state == "idle" and tb.panel is None


@pytest.mark.asyncio
async def test_test_tone_does_not_end_a_call_that_took_the_speaker():
    sock = _udp_listener()
    tb = Talkback()
    client = FakeTalkbackClient(f"rtp://127.0.0.1:{sock.getsockname()[1]}")
    tone = asyncio.create_task(tb.test_tone(client, CAM, seconds=3))
    await asyncio.sleep(0.5)
    # a panel answers a ring while the test tone plays
    assert await tb.start("g2", client, CAM, 0.0, input_args=[
        "-re", "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=8000"])
    await tone
    assert tb.state == "active" and tb.panel == "g2"
    await tb.stop()
    sock.close()


class SlowProtect:
    """Protect taking its time to open the talkback session."""
    configured = True

    def __init__(self, url, delay=1.0, fail=False):
        self.url, self.delay, self.fail = url, delay, fail

    async def create_talkback(self, cam):
        await asyncio.sleep(self.delay)
        if self.fail:
            raise ProtectError("talkback-session -> HTTP 500")
        return TalkbackSession(self.url, "opus", 24000)


@pytest.mark.asyncio
async def test_hanging_up_does_not_wait_for_a_slow_protect():
    tb = Talkback()
    start = asyncio.create_task(tb.start("g1", SlowProtect("rtp://127.0.0.1:9", 1.0), CAM))
    await asyncio.sleep(0.05)
    assert tb.state == "starting" and tb.panel == "g1"
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await tb.stop()                          # the panel hangs up
    assert loop.time() - t0 < 0.2            # not blocked by the Protect request
    assert tb.state == "idle" and tb.panel is None
    assert await start is False              # the late answer starts nothing
    assert tb._proc is None and tb.state == "idle"


@pytest.mark.asyncio
async def test_failed_start_releases_the_panel():
    tb = Talkback()
    assert await tb.start("g2", SlowProtect("rtp://127.0.0.1:9", 0.01, fail=True), CAM) is False
    assert tb.state == "error" and tb.panel is None


@pytest.mark.asyncio
async def test_cancelled_start_leaves_talkback_idle():
    tb = Talkback()
    start = asyncio.create_task(tb.start("g1", SlowProtect("rtp://127.0.0.1:9", 5), CAM))
    await asyncio.sleep(0.05)
    start.cancel()                           # the ring session ended meanwhile
    with pytest.raises(asyncio.CancelledError):
        await start
    assert tb.state == "idle" and tb.panel is None


@pytest.mark.asyncio
async def test_finished_test_tone_releases_the_panel():
    sock = _udp_listener()
    tb = Talkback()
    client = FakeTalkbackClient(f"rtp://127.0.0.1:{sock.getsockname()[1]}")
    assert await tb.start("g1", client, CAM, 0.0, input_args=[
        "-f", "lavfi", "-t", "0.2", "-i", "sine=frequency=500:sample_rate=8000"])
    for _ in range(40):
        await asyncio.sleep(0.05)
        if tb.state == "idle":
            break
    sock.close()
    assert tb.state == "idle" and tb.panel is None
