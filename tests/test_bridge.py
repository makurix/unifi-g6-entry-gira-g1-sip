"""Tests for bridge.py."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

_TMP = tempfile.mkdtemp(prefix="gira-test-")
os.environ.update({
    "GIRA_CONFIG_FILE": os.path.join(_TMP, "config.env"),
    "GIRA_PREVIEW_CMD": (f"{sys.executable} -c \"import sys; "
                         f"sys.stdout.buffer.write(bytes([255, 216]) + b'jpeg')\""),
    "GIRA_FEED_FILE": os.path.join(_TMP, "feed.stats"),
    "GIRA_SUPERVISOR_SOCK": os.path.join(_TMP, "nonexistent.sock"),
    "GIRA_LOG_DIR": os.path.join(_TMP, "logs"),
    "UNIFI_RTSP_URL": "rtsp://192.168.1.1:7447/teststream",
    "G1_PANEL_1_SIP": "sip:panel1@192.168.1.100",
    "G1_PANEL_2_SIP": "sip:panel2@192.168.1.101",
    "PROTECT_HOST": "192.168.30.1",
    "PROTECT_API_KEY": "abcdefgh12345",
    "PROTECT_CAMERA_ID": "aaaaaaaaaaaa",
})
os.makedirs(os.environ["GIRA_LOG_DIR"], exist_ok=True)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import bridge as wl

CONFIG = os.environ["GIRA_CONFIG_FILE"]
LOGS = os.environ["GIRA_LOG_DIR"]


async def settle():
    """Let background tasks the request spawned (e.g. a deferred restart) run."""
    for _ in range(5):
        await asyncio.sleep(0)



@pytest.fixture(autouse=True, scope="session")
def _remove_tmp_dir():
    """The module-level temp dir (config, feed stats, logs) is removed after the run."""
    yield
    shutil.rmtree(_TMP, ignore_errors=True)


def _reset_module_state():
    for path in (CONFIG, os.environ["GIRA_FEED_FILE"]):
        if os.path.exists(path):
            os.remove(path)
    os.makedirs(LOGS, exist_ok=True)
    for name in os.listdir(LOGS):              # log text of one test must not reach the next
        os.remove(os.path.join(LOGS, name))
    wl.last_ring_time = 0
    wl.last_ring_result.clear()
    wl._invalidate_status()
    # locks bind to the event loop of their first contended use; every test has its own loop
    wl.call_lock = asyncio.Lock()
    wl._protect_lock = asyncio.Lock()
    wl._preview_lock = asyncio.Lock()
    wl.active_session = None
    wl.panel_calls.clear()
    wl.baresip_clients.clear()
    wl._bg_tasks.clear()                      # tasks of a closed loop of an earlier test
    wl._pending_restart.clear()
    wl._restart_waiting = False
    wl._preview_cache.update(t=0.0, data=None)
    wl._preview_proc = None
    wl._protect_sig = ()
    wl.protect_client = None
    wl.ring_listener = None
    wl.talkback.panel = None
    wl.talkback.state = "idle"
    wl.talkback.last_error = ""
    wl.load_config_to_cache()


@pytest.fixture(autouse=True)
def reset_state():
    _reset_module_state()
    yield
    _reset_module_state()


@pytest_asyncio.fixture
async def client():
    from httpx import ASGITransport, AsyncClient
    with patch.object(wl, "fetch_all_statuses", new=AsyncMock(return_value={
            "ffmpeg_loopback": "active", "baresip_g1": "active",
            "baresip_g2": "active", "bridge": "active"})), \
            patch.object(wl, "apply_protect_config", new=AsyncMock()):
        async with AsyncClient(transport=ASGITransport(app=wl.app, client=("127.0.0.1", 1234)),
                               base_url="http://testserver") as c:
            yield c


# ---------------------------------------------------------------- config
class TestConfig:
    def test_env_values_used_without_file(self):
        assert wl.cached_config["G1_PANEL_1_SIP"] == "sip:panel1@192.168.1.100"
        assert wl.cached_config["VIDEO_LAYOUT"] == "portrait_face"
        assert wl.cached_config["PROTECT_STREAM_QUALITY"] == "medium"

    def test_file_overrides_env(self):
        with open(CONFIG, "w") as f:
            f.write("G1_PANEL_1_SIP='sip:new@10.0.0.5'\nDEBUG_LOGGING='TRUE'\n")
        wl.load_config_to_cache()
        assert wl.cached_config["G1_PANEL_1_SIP"] == "sip:new@10.0.0.5"
        assert wl.cached_config["DEBUG_LOGGING"] == "true"

    def test_removed_options_fall_back(self):
        """Values of options that no longer exist must not break anything."""
        with open(CONFIG, "w") as f:
            f.write("VIDEO_PROFILE='wide'\nVIDEO_LAYOUT='landscape_legacy'\n"
                    "PROTECT_STREAM_QUALITY='ultra'\nVIDEO_DIRECTION='sendrecv'\n")
        wl.load_config_to_cache()
        assert wl.cached_config["VIDEO_PROFILE"] == "vga"
        assert wl.cached_config["VIDEO_LAYOUT"] == "portrait_face"
        assert wl.cached_config["PROTECT_STREAM_QUALITY"] == "medium"
        assert "VIDEO_DIRECTION" not in wl.cached_config

    def test_hostport(self):
        assert wl._hostport("127.0.0.1:4445", 1) == ("127.0.0.1", 4445)
        assert wl._hostport("garbage", 4444) == ("garbage", 4444)

    def test_config_export_is_shell_safe(self):
        import subprocess
        with open(CONFIG, "w") as f:
            f.write("G1_PANEL_1_SIP='x; touch /tmp/pwned_gira'\n")
        out = subprocess.run([sys.executable, os.path.join(os.path.dirname(wl.__file__),
                              "config_export.py")], capture_output=True, text=True,
                             env=dict(os.environ)).stdout
        res = subprocess.run(["bash", "-c", out + '\nprintf "%s" "$G1_PANEL_1_SIP"'],
                             capture_output=True, text=True)
        assert res.stdout == "x; touch /tmp/pwned_gira"
        assert not os.path.exists("/tmp/pwned_gira")


class TestConfigUpdateModel:
    def _valid(self, **kw):
        data = dict(PROTECT_HOST="192.168.30.1", PROTECT_API_KEY="abcdefgh12345",
                    PROTECT_CAMERA_ID="aaaaaaaaaaaa", G1_PANEL_1_SIP="sip:a@1.2.3.4",
                    G1_PANEL_2_SIP="", CALL_DURATION_SEC=30,
                    MAX_TALK_SEC=180, VIDEO_LAYOUT="portrait_face", VIDEO_CROP_TOP=0.15,
                    VIDEO_FPS=15, TALKBACK_GAIN_DB=0)
        data.update(kw)
        return wl.ConfigUpdate(**data)

    def test_valid(self):
        assert self._valid().VIDEO_LAYOUT == "portrait_face"

    @pytest.mark.parametrize("kw", [
        {"G1_PANEL_1_SIP": "panel@1.2.3.4"},
        {"G1_PANEL_1_SIP": ""},
        {"PROTECT_HOST": "http://console"},
        {"PROTECT_HOST": ""},
        {"PROTECT_API_KEY": ""},
        {"PROTECT_CAMERA_ID": ""},
        {"PROTECT_STREAM_QUALITY": "ultra"},
        {"VIDEO_LAYOUT": "landscape_legacy"},
        {"VIDEO_PROFILE": "wide"},
        {"CALL_DURATION_SEC": 2},
        {"MAX_TALK_SEC": 5000},
        {"VIDEO_LAYOUT": "fisheye"},
        {"VIDEO_CROP_TOP": 0.9},
        {"VIDEO_FPS": 60},
    ])
    def test_invalid(self, kw):
        with pytest.raises(Exception):
            self._valid(**kw)

    def test_panel2_optional(self):
        assert self._valid(G1_PANEL_2_SIP=" ").G1_PANEL_2_SIP == ""
        with pytest.raises(Exception):
            self._valid(G1_PANEL_2_SIP="panel@1.2.3.4")


# ---------------------------------------------------------------- trigger
class TestTriggerSipCalls:
    @pytest.mark.asyncio
    async def test_runs_ring_session_with_config(self):
        fake = MagicMock(connected=True)
        fake.command = AsyncMock(return_value={"ok": True})
        wl.baresip_clients.update({"g1": fake, "g2": fake})
        wl.cached_config.update({"CALL_DURATION_SEC": "1", "MAX_TALK_SEC": "60"})
        captured = {}

        class FakeSession:
            def __init__(self, panels, ring, talk, **kw):
                captured.update(panels=panels, ring=ring, talk=talk, **kw)
                self.state, self.answered_by = "ringing", None

            async def run(self):
                captured["active"] = wl.active_session is self
                from call_manager import RingResult
                return RingResult(outcome="timeout")

        try:
            with patch.object(wl, "RingSession", FakeSession):
                await wl.trigger_sip_calls()
        finally:
            wl.baresip_clients.clear()
        assert [p.uri for p in captured["panels"]] == ["sip:panel1@192.168.1.100",
                                                       "sip:panel2@192.168.1.101"]
        assert captured["ring"] == 1 and captured["talk"] == 60
        assert captured["active"] is True
        assert wl.active_session is None
        assert wl.last_ring_result["outcome"] == "timeout"
        # no camera picture (no feed stats) -> the panels still ring, without video
        assert captured["with_video"] is False and wl.last_ring_result["video"] is False
        assert set(wl.last_ring_result["peak"]) == {"cpu", "core_max", "temp_c", "fps_min"}

    @pytest.mark.asyncio
    async def test_rings_with_video_when_feed_is_live(self):
        fake = MagicMock(connected=True)
        fake.command = AsyncMock(return_value={"ok": True})
        wl.baresip_clients.update({"g1": fake})
        captured = {}

        class FakeSession:
            def __init__(self, panels, ring, talk, **kw):
                captured.update(kw)
                self.state, self.answered_by = "ringing", None

            async def run(self):
                from call_manager import RingResult
                return RingResult(outcome="timeout")

        with open(os.environ["GIRA_FEED_FILE"], "w") as f:
            f.write("fps=15.0\nspeed=1.00x\nframes=30\n")
        try:
            with patch.object(wl, "RingSession", FakeSession):
                await wl.trigger_sip_calls()
        finally:
            wl.baresip_clients.clear()
            os.remove(os.environ["GIRA_FEED_FILE"])
        assert captured["with_video"] is True

    @pytest.mark.asyncio
    async def test_hanging_baresip_is_restarted(self):
        """ctrl connected but no answer (baresip stuck) -> restart that instance only."""
        fake = MagicMock(connected=True)
        fake.name = "g1"
        fake.command = AsyncMock(return_value={"ok": True})
        wl.baresip_clients.update({"g1": fake})
        wl.cached_config.update({"G1_PANEL_2_SIP": ""})

        class Stuck:
            def __init__(self, *a, **kw):
                self.state, self.answered_by = "ringing", None

            async def run(self):
                from call_manager import RingResult
                return RingResult(outcome="timeout", unresponsive=["g1"])

        try:
            with patch.object(wl, "RingSession", Stuck), \
                 patch.object(wl, "async_restart_services", new=AsyncMock()) as rs:
                await wl.trigger_sip_calls()
        finally:
            wl.baresip_clients.clear()
        rs.assert_awaited_once_with(["baresip_g1"])

    @pytest.mark.asyncio
    async def test_no_targets(self):
        wl.cached_config.update({"G1_PANEL_1_SIP": "", "G1_PANEL_2_SIP": ""})
        with patch.object(wl, "RingSession") as rs:
            await wl.trigger_sip_calls()
        rs.assert_not_called()

    @pytest.mark.asyncio
    async def test_events_routed_to_active_session(self):
        session = MagicMock()
        wl.active_session = session
        await wl.on_baresip_event("g1", {"class": "call", "type": "CALL_RINGING"})
        session.push_event.assert_called_once()
        wl.active_session = None
        await wl.on_baresip_event("g1", {"class": "call", "type": "CALL_RINGING"})

    @pytest.mark.asyncio
    async def test_session_exception_is_logged_and_hung_up(self):
        fake = MagicMock(connected=True)
        fake.command = AsyncMock(return_value={"ok": True})
        wl.baresip_clients.update({"g1": fake})
        wl.cached_config.update({"G1_PANEL_2_SIP": ""})

        class Boom:
            def __init__(self, *a, **kw):
                self.state, self.answered_by = "ringing", None

            async def run(self):
                raise RuntimeError("boom")

        try:
            with patch.object(wl, "RingSession", Boom):
                await wl.trigger_sip_calls()      # must not raise
        finally:
            wl.baresip_clients.clear()
        fake.command.assert_awaited_with("hangupall")
        assert wl.active_session is None and not wl.call_lock.locked()
        # the failure shows on the dashboard - not the previous ring's result
        assert wl.last_ring_result["outcome"] == "error"
        assert "peak" in wl.last_ring_result

    @pytest.mark.asyncio
    async def test_spawn_keeps_reference_until_done(self):
        done = asyncio.Event()

        async def job():
            await done.wait()

        t = wl.spawn(job())
        assert t in wl._bg_tasks
        done.set()
        await t
        await asyncio.sleep(0)
        assert t not in wl._bg_tasks


# ---------------------------------------------------------------- supervisor
class TestSupervisor:
    @pytest.mark.parametrize("vals,expected", [
        (("active", "active", "active"), "online"),
        (("failed", "inactive", "unknown"), "offline"),
        (("active", "failed", "active"), "degraded"),
    ])
    def test_system_status(self, vals, expected):
        assert wl._compute_system_status(*vals) == expected

    @pytest.mark.asyncio
    async def test_restart_refuses_unknown(self):
        with patch.object(wl, "_supervisorctl", new=AsyncMock()) as sc:
            await wl.async_restart_services(["ffmpeg_loopback", "sshd"])
        sc.assert_not_called()

    @pytest.mark.asyncio
    async def test_restart_calls_supervisorctl(self):
        with patch.object(wl, "_supervisorctl", new=AsyncMock(return_value=(0, ""))) as sc:
            await wl.async_restart_services(["baresip_g1", "baresip_g2"])
        sc.assert_awaited_once_with("restart", "baresip_g1", "baresip_g2", timeout=60.0)

    @pytest.mark.asyncio
    async def test_self_restart_runs_detached(self):
        with patch.object(wl.subprocess, "Popen") as popen, \
             patch.object(wl, "_supervisorctl", new=AsyncMock()) as sc:
            await wl.async_restart_services(["ffmpeg_loopback", "bridge"])
        sc.assert_not_called()
        assert popen.call_args.kwargs["start_new_session"] is True
        assert popen.call_args.args[0][-2:] == ["ffmpeg_loopback", "bridge"]

    @pytest.mark.asyncio
    async def test_status_via_xmlrpc(self):
        with patch.object(wl, "_supervisor_states_sync",
                          return_value={"baresip_g1": "active"}), \
             patch.object(wl, "_supervisorctl", new=AsyncMock()) as sc:
            assert (await wl.fetch_all_statuses())["baresip_g1"] == "active"
        sc.assert_not_called()

    @pytest.mark.asyncio
    async def test_status_cached(self):
        with patch.object(wl, "_supervisor_states_sync",
                          return_value={"baresip_g1": "active"}) as states:
            await wl.fetch_all_statuses()
            assert (await wl.fetch_all_statuses())["baresip_g1"] == "active"
        assert states.call_count == 1


# ---------------------------------------------------------------- logs
class TestLogs:
    def _write(self, name, text, mode="w"):
        with open(os.path.join(LOGS, f"{name}.log"), mode) as f:
            f.write(text)

    def test_missing_file(self):
        assert wl.read_service_log("nope") == ("No logs available.", None, True)

    def test_tail_and_incremental(self):
        self._write("baresip_g1", "".join(f"line {i}\n" for i in range(500)))
        text, cur, reset = wl.read_service_log("baresip_g1", lines=3)
        assert reset
        assert text == "line 497\nline 498\nline 499"
        self._write("baresip_g1", "new 1\nnew 2\n", mode="a")
        text2, cur2, reset = wl.read_service_log("baresip_g1", after_cursor=cur)
        assert text2 == "new 1\nnew 2" and not reset
        assert wl.read_service_log("baresip_g1", after_cursor=cur2)[0] == ""

    def test_ansi_codes_removed(self):
        self._write("baresip_g2", "\x1b[31maudio: start failed\n\x1b[;mok\n")
        assert wl.read_service_log("baresip_g2")[0] == "audio: start failed\nok"

    def test_truncated_file_returns_tail(self):
        self._write("ffmpeg_loopback", "a\n" * 100)
        _, cur, _ = wl.read_service_log("ffmpeg_loopback")
        self._write("ffmpeg_loopback", "fresh\n")
        text, _, reset = wl.read_service_log("ffmpeg_loopback", after_cursor=cur)
        assert text == "fresh" and reset


# ---------------------------------------------------------------- endpoints
FORM = {"PROTECT_HOST": "192.168.30.1", "PROTECT_API_KEY": "abcdefgh12345",
        "PROTECT_CAMERA_ID": "aaaaaaaaaaaa", "PROTECT_STREAM_QUALITY": "medium",
        "G1_PANEL_1_SIP": "sip:p1@192.168.1.100", "G1_PANEL_2_SIP": "",
        "CALL_DURATION_SEC": "30", "MAX_TALK_SEC": "180",
        "VIDEO_LAYOUT": "portrait_face", "VIDEO_CROP_TOP": "0.15", "VIDEO_FPS": "15", "VIDEO_PROFILE": "vga",
        "TALKBACK_ENABLED": "true", "TALKBACK_GAIN_DB": "0"}


class TestEndpoints:
    @pytest.mark.asyncio
    async def test_dashboard_renders(self, client):
        r = await client.get("/")
        assert r.status_code == 200
        assert "Video layout" in r.text and "Raspberry Pi" in r.text
        for gone in ("webhook", "Webhook", "RTSP", "VIDEO_DIRECTION"):
            assert gone not in r.text

    @pytest.mark.asyncio
    async def test_webhook_endpoint_is_gone(self, client):
        assert (await client.post("/webhook", json={})).status_code == 404

    @pytest.mark.asyncio
    async def test_logs_page_renders(self, client):
        r = await client.get("/logs")
        assert r.status_code == 200

    @pytest.mark.asyncio
    async def test_health(self, client):
        r = await client.get("/health")              # no baresip connected in this test
        assert r.status_code == 503 and r.json()["sip"] is False
        wl.baresip_clients["g1"] = MagicMock(connected=True)
        try:
            r = await client.get("/health")
        finally:
            wl.baresip_clients.clear()
        assert r.status_code == 200 and r.json()["status"] == "ok"

    @pytest.mark.asyncio
    async def test_api_status(self, client):
        d = (await client.get("/api/status")).json()
        assert d["system"] == "online" and d["call"]["state"] == "idle"
        assert d["pi"]["cores"] >= 1 and 0 < d["pi"]["mem_pct"] < 100
        assert isinstance(d["pi"]["warnings"], list)

    @pytest.mark.asyncio
    async def test_api_logs_bad_cursor_json(self, client):
        r = await client.get("/api/logs", params={"cursors": "{broken"})
        assert r.status_code == 200 and "logs" in r.json()

    @pytest.mark.asyncio
    async def test_save_config_only_sip_change_no_restart(self, client):
        with patch.object(wl, "async_restart_services", new=AsyncMock()) as rs:
            r = await client.post("/update-config", data=FORM, follow_redirects=False)
            await settle()
        assert r.status_code == 303 and "Settings%20saved" in r.headers["location"]
        rs.assert_not_called()
        assert wl.cached_config["G1_PANEL_1_SIP"] == "sip:p1@192.168.1.100"
        assert "G1_PANEL_1_SIP='sip:p1@192.168.1.100'" in open(CONFIG).read()
        # unchanged values are not rewritten
        assert "MAX_TALK_SEC" not in open(CONFIG).read()

    @pytest.mark.asyncio
    async def test_save_config_talkback_switch_restarts_only_baresip(self, client):
        with patch.object(wl, "async_restart_services", new=AsyncMock()) as rs:
            await client.post("/update-config", data={k: v for k, v in FORM.items()
                                                      if k != "TALKBACK_ENABLED"},
                              follow_redirects=False)
            await settle()
        rs.assert_awaited_once_with(["baresip_g1", "baresip_g2"])

    @pytest.mark.asyncio
    async def test_save_config_no_changes(self, client):
        wl.cached_config.update({"G1_PANEL_1_SIP": "sip:p1@192.168.1.100", "G1_PANEL_2_SIP": ""})
        r = await client.post("/update-config", data=FORM, follow_redirects=False)
        await settle()
        assert "No%20changes" in r.headers["location"]

    @pytest.mark.asyncio
    async def test_save_config_layout_change_restarts(self, client):
        data = dict(FORM, VIDEO_LAYOUT="portrait_full")
        with patch.object(wl, "async_restart_services", new=AsyncMock()) as rs:
            r = await client.post("/update-config", data=data, follow_redirects=False)
            await settle()
        assert "restarting" in r.headers["location"]
        rs.assert_awaited_once_with(["ffmpeg_loopback"])

    @pytest.mark.asyncio
    async def test_save_config_invalid(self, client):
        r = await client.post("/update-config", data=dict(FORM, G1_PANEL_1_SIP="nope"),
                              follow_redirects=False)
        await settle()
        assert "Validation%20Failed" in r.headers["location"]
        assert not os.path.exists(CONFIG)

    @pytest.mark.asyncio
    async def test_csrf_blocked(self, client):
        r = await client.post("/update-config", data=FORM,
                              headers={"origin": "http://evil.com", "host": "testserver"})
        await settle()
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_test_ring(self, client):
        with patch.object(wl, "trigger_sip_calls", new=AsyncMock()):
            r = await client.post("/test-ring", follow_redirects=False)
        assert r.status_code == 303

    @pytest.mark.asyncio
    async def test_restart_system(self, client):
        with patch.object(wl, "async_restart_services", new=AsyncMock()) as rs:
            r = await client.post("/restart-system", follow_redirects=False)
        assert r.status_code == 303
        rs.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_test_ring_while_call_running(self, client):
        await wl.call_lock.acquire()
        try:
            r = await client.post("/test-ring", follow_redirects=False)
        finally:
            wl.call_lock.release()
        assert "already" in r.headers["location"]

    @pytest.mark.asyncio
    async def test_hangup_endpoint(self, client):
        fake = MagicMock(connected=True, name="g1")
        fake.command = AsyncMock(return_value={"ok": True})
        wl.baresip_clients["g1"] = fake
        try:
            r = await client.post("/hangup", follow_redirects=False)
        finally:
            wl.baresip_clients.clear()
        assert r.status_code == 303
        fake.command.assert_awaited_once_with("hangupall")

    @pytest.mark.asyncio
    async def test_preview(self, client):
        feed = os.environ["GIRA_FEED_FILE"]
        wl._preview_cache.update(t=0.0, data=None)
        if os.path.exists(feed):
            os.remove(feed)
        # FFmpeg not delivering -> no picture, and the dashboard shows "no preview"
        assert (await client.get("/api/preview.jpg")).status_code == 404
        assert (await client.get("/api/status")).json()["preview"] is False
        with open(feed, "w") as f:
            f.write("fps=15.0\nspeed=1.00x\nframes=30\n")
        r = await client.get("/api/preview.jpg")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert r.content == b"\xff\xd8jpeg"
        assert r.headers["content-length"] == "6"
        assert (await client.get("/api/status")).json()["preview"] is True
        # stats left over from a dead FFmpeg must not count as live
        old = os.path.getmtime(feed) - 60
        os.utime(feed, (old, old))
        assert (await client.get("/api/preview.jpg")).status_code == 404
        os.remove(feed)

    @pytest.mark.asyncio
    async def test_preview_not_grabbed_during_call(self, client):
        with open(os.environ["GIRA_FEED_FILE"], "w") as f:
            f.write("fps=15.0\nspeed=1.00x\nframes=30\n")
        wl._preview_cache.update(t=0.0, data=b"\xff\xd8old")
        wl.active_session = MagicMock(state="ringing", answered_by=None)
        try:
            with patch.object(wl.asyncio, "create_subprocess_exec") as spawn:
                r = await client.get("/api/preview.jpg")
            spawn.assert_not_called()
            assert r.status_code == 404           # no old frame shown as live
        finally:
            wl.active_session = None
            wl._preview_cache.update(t=0.0, data=None)
            os.remove(os.environ["GIRA_FEED_FILE"])

    @pytest.mark.asyncio
    async def test_preview_grab_failure(self, client):
        with open(os.environ["GIRA_FEED_FILE"], "w") as f:
            f.write("fps=15.0\nspeed=1.00x\nframes=30\n")
        wl._preview_cache.update(t=0.0, data=None)
        with patch.dict(os.environ, {"GIRA_PREVIEW_CMD": "false"}):
            assert (await client.get("/api/preview.jpg")).status_code == 404
        os.remove(os.environ["GIRA_FEED_FILE"])

    @pytest.mark.asyncio
    async def test_feed_stats(self, client):
        p = os.environ["GIRA_FEED_FILE"]
        with open(p, "w") as f:
            f.write("fps=14.9\nspeed=1.00x\nframes=300\n")
        feed = (await client.get("/api/status")).json()["feed"]
        assert feed == {"fps": 14.9, "speed": 1.0, "target": 15, "slow": False}
        with open(p, "w") as f:      # live RTSP: speed a bit below 1.0x is normal
            f.write("fps=14.9\nspeed=0.86x\nframes=300\n")
        assert (await client.get("/api/status")).json()["feed"]["slow"] is False
        with open(p, "w") as f:
            f.write("fps=0.8\nspeed=0.06x\nframes=30\n")
        assert (await client.get("/api/status")).json()["feed"]["slow"] is True
        old = os.path.getmtime(p) - 60
        os.utime(p, (old, old))
        assert (await client.get("/api/status")).json()["feed"] is None
        os.remove(p)

    @pytest.mark.asyncio
    async def test_api_status_call_state(self, client):
        session = MagicMock(state="talking", answered_by="g2")
        wl.active_session = session
        d = (await client.get("/api/status")).json()
        wl.active_session = None
        assert d["call"] == {"state": "talking", "answered_by": "g2"}


@pytest.mark.asyncio
async def test_fps_change_restarts_ffmpeg_and_baresip(client):
    data = dict(FORM, VIDEO_FPS="25")
    with patch.object(wl, "async_restart_services", new=AsyncMock()) as rs:
        await client.post("/update-config", data=data, follow_redirects=False)
        await settle()
    rs.assert_awaited_once_with(["ffmpeg_loopback", "baresip_g1", "baresip_g2"])
    assert wl.cached_config["VIDEO_FPS"] == "25"


# ---------------------------------------------------------------- Protect integration
class FakeProtect:
    instances = []

    def __init__(self, host, key, scheme="https"):
        self.host, self.key = host, key
        self.closed = False
        FakeProtect.instances.append(self)

    async def get_rtsp_url(self, cam, quality="low"):
        return f"rtsp://192.168.30.1:7447/Alias-{quality}"

    async def list_cameras(self):
        return [{"id": "bbbbbbbbbbbb", "name": "Garden", "state": "CONNECTED", "hasSpeaker": False},
                {"id": "aaaaaaaaaaaa", "name": "G6 Entry", "state": "CONNECTED", "hasSpeaker": True}]

    async def close(self):
        self.closed = True


API_FORM = FORM


class TestProtectIntegration:
    @pytest.mark.asyncio
    async def test_stream_fetched_when_quality_changes(self, client):
        with patch.object(wl, "ProtectClient", FakeProtect), \
             patch.object(wl, "async_restart_services", new=AsyncMock()) as rs:
            r = await client.post("/update-config", data=dict(FORM, PROTECT_STREAM_QUALITY="high"),
                                  follow_redirects=False)
            await settle()
        assert "high%20quality%20stream%20fetched" in r.headers["location"]
        assert wl.cached_config["UNIFI_RTSP_URL"] == "rtsp://192.168.30.1:7447/Alias-high"
        rs.assert_awaited_once_with(["ffmpeg_loopback"])

    @pytest.mark.asyncio
    async def test_stream_kept_when_source_unchanged(self, client):
        with patch.object(wl, "ProtectClient") as pc, \
             patch.object(wl, "async_restart_services", new=AsyncMock()):
            await client.post("/update-config", data=FORM, follow_redirects=False)
            await settle()
        pc.assert_not_called()
        assert wl.cached_config["UNIFI_RTSP_URL"] == "rtsp://192.168.1.1:7447/teststream"

    @pytest.mark.asyncio
    async def test_stream_fetched_on_first_save(self, client):
        wl.cached_config["UNIFI_RTSP_URL"] = ""
        with patch.object(wl, "ProtectClient", FakeProtect), \
             patch.object(wl, "async_restart_services", new=AsyncMock()):
            await client.post("/update-config", data=FORM, follow_redirects=False)
            await settle()
        assert wl.cached_config["UNIFI_RTSP_URL"] == "rtsp://192.168.30.1:7447/Alias-medium"

    @pytest.mark.asyncio
    async def test_protect_error_is_reported_and_nothing_saved(self, client):
        class Down(FakeProtect):
            async def get_rtsp_url(self, cam, quality="low"):
                raise wl.ProtectError("Protect not reachable at 192.168.30.9")
        with patch.object(wl, "ProtectClient", Down):
            r = await client.post("/update-config", data=dict(FORM, PROTECT_HOST="192.168.30.9"),
                                  follow_redirects=False)
            await settle()
        assert "Validation%20Failed" in r.headers["location"] and not os.path.exists(CONFIG)

    @pytest.mark.asyncio
    async def test_blank_api_key_keeps_stored_key(self, client):
        with patch.object(wl, "ProtectClient", FakeProtect), \
             patch.object(wl, "async_restart_services", new=AsyncMock()):
            await client.post("/update-config", data=dict(FORM, PROTECT_API_KEY=""),
                              follow_redirects=False)
            await settle()
        assert wl.cached_config["PROTECT_API_KEY"] == "abcdefgh12345"

    @pytest.mark.asyncio
    async def test_protect_settings_are_required(self, client):
        r = await client.post("/update-config", data=dict(FORM, PROTECT_CAMERA_ID=""),
                              follow_redirects=False)
        await settle()
        assert "Validation%20Failed" in r.headers["location"]

    @pytest.mark.asyncio
    async def test_dead_stream_link_is_replaced(self):
        """Feed stale + Protect hands out another link -> stored and FFmpeg restarted."""
        wl.protect_client = FakeProtect("192.168.30.1", "k")
        try:
            with patch.object(wl, "async_restart_services", new=AsyncMock()) as rs:
                assert await wl.refresh_stream_url() is True
                assert await wl.refresh_stream_url() is False      # now up to date
        finally:
            wl.protect_client = None
        rs.assert_awaited_once_with(["ffmpeg_loopback"])
        assert "Alias-medium" in open(CONFIG).read()
        assert wl.cached_config["UNIFI_RTSP_URL"] == "rtsp://192.168.30.1:7447/Alias-medium"

    @pytest.mark.asyncio
    async def test_stream_link_check_survives_protect_outage(self):
        class Down(FakeProtect):
            async def get_rtsp_url(self, cam, quality="low"):
                raise wl.ProtectError("down")
        wl.protect_client = Down("192.168.30.1", "k")
        try:
            assert await wl.refresh_stream_url() is False
        finally:
            wl.protect_client = None
        assert wl.cached_config["UNIFI_RTSP_URL"] == "rtsp://192.168.1.1:7447/teststream"

    @pytest.mark.asyncio
    async def test_api_key_never_rendered(self, client):
        wl.cached_config["PROTECT_API_KEY"] = "supersecretkey99"
        r = await client.get("/")
        assert "supersecretkey99" not in r.text and "saved" in r.text

    @pytest.mark.asyncio
    async def test_camera_list_endpoint_speakers_first(self, client):
        with patch.object(wl, "ProtectClient", FakeProtect):
            r = await client.post("/api/protect/cameras",
                                  data={"host": "192.168.30.1", "api_key": "abcdefgh12345"})
        assert r.status_code == 200
        assert [c["name"] for c in r.json()["cameras"]] == ["G6 Entry", "Garden"]

    @pytest.mark.asyncio
    async def test_camera_list_unexpected_error_is_json(self, client):
        class Boom(FakeProtect):
            async def list_cameras(self):
                raise KeyError("x")
        with patch.object(wl, "ProtectClient", Boom):
            r = await client.post("/api/protect/cameras",
                                  data={"host": "192.168.30.1", "api_key": "abcdefgh12345"})
        assert r.status_code == 502 and "KeyError" in r.json()["detail"]

    @pytest.mark.asyncio
    async def test_saved_key_is_never_sent_to_another_address(self, client):
        """Anyone on the LAN could otherwise point the bridge at their own server."""
        seen = []

        class Spy(FakeProtect):
            def __init__(self, host, key, scheme="https"):
                seen.append((host, key))
                super().__init__(host, key, scheme)

        with patch.object(wl, "ProtectClient", Spy), \
             patch.object(wl, "async_restart_services", new=AsyncMock()):
            r = await client.post("/api/protect/cameras", data={"host": "10.6.6.6"})
            assert r.status_code == 400 and "API key" in r.json()["detail"]
            r = await client.post("/update-config",
                                  data=dict(FORM, PROTECT_HOST="10.6.6.6", PROTECT_API_KEY=""),
                                  follow_redirects=False)
            assert "Validation%20Failed" in r.headers["location"]
            # same console: the saved key is used as before
            r = await client.post("/api/protect/cameras", data={"host": "192.168.30.1"})
            assert r.status_code == 200
        assert seen == [("192.168.30.1", "abcdefgh12345")]
        assert wl.cached_config["PROTECT_HOST"] == "192.168.30.1"

    @pytest.mark.asyncio
    async def test_new_address_with_new_key_is_accepted(self, client):
        with patch.object(wl, "ProtectClient", FakeProtect), \
             patch.object(wl, "async_restart_services", new=AsyncMock()):
            r = await client.post("/update-config",
                                  data=dict(FORM, PROTECT_HOST="192.168.30.9",
                                            PROTECT_API_KEY="newkey987654"),
                                  follow_redirects=False)
        assert "Validation" not in r.headers["location"]
        assert wl.cached_config["PROTECT_API_KEY"] == "newkey987654"

    @pytest.mark.asyncio
    async def test_camera_list_needs_key(self, client):
        wl.cached_config["PROTECT_API_KEY"] = ""
        r = await client.post("/api/protect/cameras", data={"host": "192.168.30.1"})
        assert r.status_code == 400

    @pytest.mark.asyncio
    async def test_ring_sources_are_deduplicated(self):
        with patch.object(wl, "trigger_sip_calls", new=AsyncMock()) as trig:
            assert await wl.request_ring("protect") == "ringing"
            assert await wl.request_ring("protect") == "duplicate"
            await asyncio.sleep(0)
        trig.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_ring_after_a_finished_ring_is_not_swallowed(self):
        """Visitor rings again a few seconds after the panels stopped ringing."""
        with patch.object(wl, "trigger_sip_calls", new=AsyncMock()) as trig:
            assert await wl.request_ring("protect") == "ringing"
            wl.last_ring_time -= wl.RING_MIN_INTERVAL + 0.1
            assert await wl.request_ring("protect") == "ringing"
            await asyncio.sleep(0)
        assert trig.await_count == 2

    @pytest.mark.asyncio
    async def test_second_press_while_ringing_rings_again(self):
        await wl.call_lock.acquire()
        try:
            wl.active_session = MagicMock(state="ringing")
            wl.active_session.ring_again.return_value = True
            assert await wl.request_ring("protect") == "ringing again"
            wl.active_session.ring_again.return_value = False   # e.g. talking / within 3 s
            wl.active_session.state = "talking"
            assert await wl.request_ring("protect") == "busy"
        finally:
            wl.call_lock.release()
            wl.active_session = None

    @pytest.mark.asyncio
    async def test_talkback_hook_respects_switch(self):
        with patch.object(wl.talkback, "start", new=AsyncMock()) as st:
            wl.cached_config.update({"TALKBACK_ENABLED": "false"})
            await wl._talkback_start("g1")
            st.assert_not_called()
            wl.cached_config.update({"TALKBACK_ENABLED": "true", "PROTECT_CAMERA_ID": "aaaaaaaaaaaa",
                                     "TALKBACK_GAIN_DB": "4"})
            await wl._talkback_start("g2")
        assert st.await_args.args[0] == "g2" and st.await_args.args[3] == 4.0

    @pytest.mark.asyncio
    async def test_status_reports_protect_and_talkback(self, client):
        d = (await client.get("/api/status")).json()
        assert d["protect"]["configured"] is True and d["protect"]["events"] == "off"
        assert d["talkback"]["state"] in ("idle", "off")

    def test_config_export_hides_api_key(self):
        import subprocess
        with open(CONFIG, "w") as f:
            f.write("PROTECT_API_KEY='topsecret123'\nG1_PANEL_1_SIP='sip:door@1.2.3.4'\n")
        out = subprocess.run([sys.executable, os.path.join(os.path.dirname(wl.__file__),
                              "config_export.py")], capture_output=True, text=True,
                             env=dict(os.environ)).stdout
        assert "topsecret123" not in out and "G1_PANEL_1_SIP=sip:door@1.2.3.4" in out


@pytest.mark.asyncio
async def test_video_profile_change_restarts_media(client):
    with patch.object(wl, "async_restart_services", new=AsyncMock()) as rs:
        r = await client.post("/update-config", data=dict(FORM, VIDEO_PROFILE="qvga"),
                              follow_redirects=False)
        await settle()
    assert r.status_code == 303
    rs.assert_awaited_once_with(["ffmpeg_loopback", "baresip_g1", "baresip_g2"])
    assert wl.cached_config["VIDEO_PROFILE"] == "qvga"


@pytest.mark.asyncio
async def test_video_profile_invalid(client):
    r = await client.post("/update-config", data=dict(FORM, VIDEO_PROFILE="4k"),
                          follow_redirects=False)
    await settle()
    assert "Validation%20Failed" in r.headers["location"]


def test_config_export_derives_video_size():
    import subprocess
    with open(CONFIG, "w") as f:
        f.write("VIDEO_PROFILE='qvga'\n")
    out = subprocess.run([sys.executable, os.path.join(os.path.dirname(wl.__file__),
                          "config_export.py")], capture_output=True, text=True,
                         env=dict(os.environ)).stdout
    assert "VIDEO_W=320" in out and "VIDEO_H=240" in out and "VIDEO_BITRATE=256000" in out


# ---------------------------------------------------------------- sessions opened on a panel
def _ev(etype, call_id="c1", param=None):
    return {"event": True, "class": "call", "type": etype, "id": call_id,
            "direction": "incoming", "peeruri": "sip:g1@192.168.1.21", "param": param}


@pytest_asyncio.fixture
async def panel_env():
    client = MagicMock(connected=True)
    client.command = AsyncMock(return_value={"ok": True})
    wl.baresip_clients["g1"] = client
    with patch.object(wl, "_talkback_start", new=AsyncMock()) as start, \
         patch.object(wl.talkback, "stop", new=AsyncMock()) as stop:
        yield client, start, stop
    for call in wl.panel_calls.values():
        for task in call["tasks"]:
            task.cancel()
    wl.baresip_clients.clear()
    wl.talkback.panel = None


class TestPanelSessions:
    @pytest.mark.asyncio
    async def test_camera_view_needs_no_talkback(self, panel_env, client):
        _, start, stop = panel_env
        await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
        await wl.on_baresip_event("g1", _ev("CALL_ESTABLISHED"))
        d = (await client.get("/api/status")).json()
        assert d["call"] == {"state": "panel", "answered_by": "g1", "audio": False}
        await wl.on_baresip_event("g1", _ev("CALL_CLOSED", param="Connection reset by peer"))
        await asyncio.sleep(0)
        start.assert_not_awaited()
        stop.assert_not_awaited()
        assert not wl.panel_calls
        assert (await client.get("/api/status")).json()["call"]["state"] == "idle"

    @pytest.mark.asyncio
    async def test_call_from_panel_opens_and_closes_talkback(self, panel_env):
        _, start, stop = panel_env
        await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
        await wl.on_baresip_event("g1", _ev("CALL_RTPESTAB", param="video"))
        start.assert_not_awaited()
        await wl.on_baresip_event("g1", _ev("CALL_RTPESTAB", param="audio"))
        await asyncio.sleep(0.01)
        start.assert_awaited_once_with("g1")
        assert wl.panel_session() == {"instance": "g1", "audio": True}
        wl.talkback.panel = "g1"
        await wl.on_baresip_event("g1", _ev("CALL_CLOSED"))
        await settle()
        stop.assert_awaited_once()
        assert not wl.panel_calls

    @pytest.mark.asyncio
    async def test_hangup_before_talkback_is_up_leaves_nothing_running(self, panel_env):
        _, start, stop = panel_env
        await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
        await wl.on_baresip_event("g1", _ev("CALL_RTPESTAB", param="audio"))
        wl.panel_calls.pop("c1")                 # closed while the session was still opening
        await asyncio.sleep(0.01)
        start.assert_awaited_once()
        stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_door_speaker_stays_with_a_running_ring_call(self, panel_env):
        _, start, stop = panel_env
        wl.active_session = MagicMock(state="talking", answered_by="g2")
        await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
        await wl.on_baresip_event("g1", _ev("CALL_RTPESTAB", param="audio"))
        await asyncio.sleep(0.01)
        start.assert_not_awaited()
        await wl.on_baresip_event("g1", _ev("CALL_CLOSED"))
        stop.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_session_limit_hangs_up_that_call(self, panel_env):
        client, _, _ = panel_env
        await wl.on_baresip_event("g1", _ev("CALL_INCOMING", call_id="abc"))
        await wl._limit_panel_call("g1", "abc", 0, "session limit reached")
        client.command.assert_awaited_once_with("hangup", "abc")
        assert not wl.panel_calls

    @pytest.mark.asyncio
    async def test_outgoing_ring_calls_are_not_panel_sessions(self, panel_env):
        await wl.on_baresip_event("g1", dict(_ev("CALL_OUTGOING"), direction="outgoing"))
        await wl.on_baresip_event("g1", dict(_ev("CALL_RTPESTAB", param="audio"), direction="outgoing"))
        assert not wl.panel_calls

    @pytest.mark.asyncio
    async def test_stale_session_is_dropped_when_baresip_restarts(self, panel_env):
        client, _, _ = panel_env
        await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
        client.connected = False
        assert wl.panel_session() is None
        await asyncio.sleep(0.01)
        assert not wl.panel_calls

    @pytest.mark.asyncio
    async def test_no_preview_grab_during_panel_session(self, panel_env):
        await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
        wl._preview_cache.update(t=0.0, data=b"\xff\xd8old")
        try:
            with patch.object(wl.asyncio, "create_subprocess_exec") as spawn:
                assert await wl.grab_preview() is None    # no old frame shown as live
            spawn.assert_not_called()
        finally:
            wl._preview_cache.update(t=0.0, data=None)


# ---------------------------------------------------------------- review #2
@pytest.mark.asyncio
async def test_settings_saved_during_a_call_restart_after_it(client):
    await client.post("/update-config", data=FORM, follow_redirects=False)
    await settle()
    with patch.object(wl, "async_restart_services", new=AsyncMock()) as rs, \
         patch.object(wl, "IDLE_POLL_SEC", 0.01):
        await wl.call_lock.acquire()
        try:
            r = await client.post("/update-config", data=dict(FORM, VIDEO_FPS="10"),
                                  follow_redirects=False)
            assert "after%20the%20running%20call" in r.headers["location"]
            await client.post("/update-config", data=dict(FORM, VIDEO_FPS="10",
                                                          VIDEO_PROFILE="qvga"),
                              follow_redirects=False)
            await asyncio.sleep(0.05)
            rs.assert_not_awaited()                  # the call keeps running
        finally:
            wl.call_lock.release()
        await asyncio.sleep(0.05)
        # two saves during the call -> one restart afterwards, covering both
        rs.assert_awaited_once_with(["ffmpeg_loopback", "baresip_g1", "baresip_g2"])


@pytest.mark.asyncio
async def test_test_talkback_refused_during_panel_session(panel_env, client):
    await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
    with patch.object(wl.talkback, "test_tone", new=AsyncMock()) as tone:
        r = await client.post("/test-talkback", follow_redirects=False)
    assert "call%20is%20running" in r.headers["location"]
    tone.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_grab_is_stopped_when_a_call_starts():
    proc = await asyncio.create_subprocess_exec("sleep", "30")
    wl._preview_proc = proc
    try:
        await wl.stop_preview_grab()
        assert proc.returncode is not None
    finally:
        wl._preview_proc = None
    await wl.stop_preview_grab()                     # nothing running: no error


@pytest.mark.asyncio
async def test_no_preview_grab_while_a_ring_is_starting():
    with open(os.environ["GIRA_FEED_FILE"], "w") as f:
        f.write("fps=15.0\nspeed=1.00x\nframes=30\n")
    wl._preview_cache.update(t=0.0, data=b"\xff\xd8old")
    await wl.call_lock.acquire()
    try:
        with patch.object(wl.asyncio, "create_subprocess_exec") as spawn_proc:
            assert await wl.grab_preview() is None
        spawn_proc.assert_not_called()
    finally:
        wl.call_lock.release()
        wl._preview_cache.update(t=0.0, data=None)
        os.remove(os.environ["GIRA_FEED_FILE"])


@pytest.mark.asyncio
async def test_panel_hangup_does_not_block_baresip_events(panel_env):
    _, _start, stop = panel_env
    gate = asyncio.Event()

    async def slow_stop():                           # FFmpeg takes its time to stop
        await gate.wait()
    stop.side_effect = slow_stop
    await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
    await wl.on_baresip_event("g1", _ev("CALL_RTPESTAB", param="audio"))
    await asyncio.sleep(0.01)
    wl.talkback.panel = "g1"
    await asyncio.wait_for(wl.on_baresip_event("g1", _ev("CALL_CLOSED")), 0.5)
    gate.set()
    await settle()
    stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_panel_session_is_dropped_after_baresip_reconnects(panel_env):
    client, _, _ = panel_env
    client.generation = 1
    await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
    assert wl.panel_session() is not None
    client.generation = 2                    # baresip restarted, ctrl already reconnected
    assert wl.panel_session() is None
    await settle()
    assert not wl.panel_calls and not wl.call_in_progress()


@pytest.mark.asyncio
async def test_hanging_ring_session_stops_talkback():
    fake = MagicMock(connected=True)
    fake.name = "g1"
    fake.command = AsyncMock(return_value={"ok": True})
    wl.baresip_clients.update({"g1": fake})
    wl.cached_config.update({"G1_PANEL_2_SIP": ""})

    class Hangs:
        def __init__(self, *a, **kw):
            self.state, self.answered_by, self.rings = "talking", "g1", 1

        async def run(self):
            await asyncio.sleep(60)

    try:
        with patch.object(wl, "RingSession", Hangs), \
             patch.object(wl, "session_time_limit", lambda ring, talk: 0.1), \
             patch.object(wl.talkback, "stop", new=AsyncMock()) as stop:
            await wl.trigger_sip_calls()
    finally:
        wl.baresip_clients.clear()
    stop.assert_awaited()                    # never leave the door speaker streaming
    assert wl.last_ring_result["outcome"] == "error"


# ---------------------------------------------------------------- external review, phase 1
@pytest.mark.asyncio
async def test_preview_rechecks_for_a_call_after_waiting_for_the_lock():
    with open(os.environ["GIRA_FEED_FILE"], "w") as f:
        f.write("fps=15.0\nspeed=1.00x\nframes=30\n")
    wl._preview_cache.update(t=0.0, data=b"\xff\xd8old")
    try:
        with patch.object(wl.asyncio, "create_subprocess_exec") as spawn_proc:
            async with wl._preview_lock:          # another dashboard is grabbing
                waiter = asyncio.create_task(wl.grab_preview())
                await asyncio.sleep(0.01)
                await wl.call_lock.acquire()      # ... and a ring starts meanwhile
            try:
                assert await waiter is None
            finally:
                wl.call_lock.release()
        spawn_proc.assert_not_called()            # never opens the camera during a call
    finally:
        wl._preview_cache.update(t=0.0, data=None)
        os.remove(os.environ["GIRA_FEED_FILE"])


@pytest.mark.asyncio
async def test_failure_at_ring_start_never_leaves_a_session_behind():
    fake = MagicMock(connected=True)
    fake.name = "g1"
    fake.command = AsyncMock(return_value={"ok": True})
    wl.baresip_clients.update({"g1": fake})
    wl.cached_config.update({"G1_PANEL_2_SIP": ""})
    try:
        with patch.object(wl, "stop_preview_grab", new=AsyncMock(side_effect=ProcessLookupError)):
            await wl.trigger_sip_calls()
    finally:
        wl.baresip_clients.clear()
    assert wl.active_session is None and not wl.call_lock.locked()
    assert wl.last_ring_result["outcome"] == "error"


def test_web_app_has_a_shutdown_timeout():
    conf = open(os.path.join(os.path.dirname(wl.__file__), "..", "docker", "supervisord.conf")).read()
    assert "--timeout-graceful-shutdown" in conf


# ---------------------------------------------------------------- external review, phase 2
@pytest.mark.asyncio
async def test_save_during_a_running_restart_is_not_lost():
    done = []
    gate = asyncio.Event()

    async def slow_restart(services):
        done.append(list(services))
        if len(done) == 1:
            await gate.wait()                     # supervisorctl still busy

    with patch.object(wl, "async_restart_services", side_effect=slow_restart):
        first = asyncio.create_task(wl.restart_when_idle(["baresip_g1", "baresip_g2"]))
        await asyncio.sleep(0.01)
        await wl.restart_when_idle(["ffmpeg_loopback"])     # saved while restarting
        assert len(done) == 1                     # no second supervisorctl in parallel
        gate.set()
        await first
    assert done == [["baresip_g1", "baresip_g2"], ["ffmpeg_loopback"]]
    assert not wl._restart_waiting and not wl._pending_restart


def test_restart_waits_out_the_longest_possible_call():
    assert wl.session_time_limit(120, 600) <= wl.MAX_RESTART_WAIT
    assert wl.MAX_RESTART_WAIT >= wl.PANEL_SESSION_MAX_SEC


@pytest.mark.asyncio
async def test_new_stream_link_during_a_call_restarts_ffmpeg_after_it():
    wl.protect_client = FakeProtect("192.168.30.1", "k")
    try:
        with patch.object(wl, "async_restart_services", new=AsyncMock()) as rs, \
             patch.object(wl, "IDLE_POLL_SEC", 0.01):
            await wl.call_lock.acquire()
            try:
                task = asyncio.create_task(wl.refresh_stream_url())
                await asyncio.sleep(0.05)
                rs.assert_not_awaited()           # the call keeps its video
            finally:
                wl.call_lock.release()
            assert await task is True
        rs.assert_awaited_once_with(["ffmpeg_loopback"])
    finally:
        wl.protect_client = None


@pytest.mark.asyncio
async def test_supervisorctl_timeout_leaves_no_process(tmp_path, monkeypatch):
    marker = f"gira-test-{os.getpid()}"
    fake = tmp_path / "supervisorctl"
    fake.write_text(f"#!/bin/sh\nexec {sys.executable} -c 'import time; time.sleep(30)' {marker}\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    with pytest.raises(TimeoutError):
        await wl._supervisorctl("status", timeout=0.2)
    left = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout
    assert left == ""


@pytest.mark.asyncio
async def test_failed_status_is_not_cached():
    wl._invalidate_status()
    with patch.object(wl, "_supervisor_states_sync", side_effect=OSError("socket")):
        assert await wl.fetch_all_statuses() == {}
    with patch.object(wl, "_supervisor_states_sync", return_value={"bridge": "active"}):
        assert await wl.fetch_all_statuses() == {"bridge": "active"}   # asked again
    wl._invalidate_status()


@pytest.mark.asyncio
async def test_status_fetched_before_a_restart_is_not_cached():
    wl._invalidate_status()

    def slow_states():
        time.sleep(0.1)
        return {"baresip_g1": "active"}

    with patch.object(wl, "_supervisor_states_sync", side_effect=slow_states):
        task = asyncio.create_task(wl.fetch_all_statuses())
        await asyncio.sleep(0.02)
        wl._invalidate_status()                  # a restart happened meanwhile
        await task
    assert wl._status_cache is None
    wl._invalidate_status()


@pytest.mark.asyncio
async def test_protect_reconfiguration_runs_one_at_a_time():
    running, overlap = [0], []

    async def slow_apply():
        running[0] += 1
        overlap.append(running[0])
        await asyncio.sleep(0.05)
        running[0] -= 1

    with patch.object(wl, "_apply_protect_config", side_effect=slow_apply):
        await asyncio.gather(wl.apply_protect_config(), wl.apply_protect_config())
    assert max(overlap) == 1


@pytest.mark.asyncio
async def test_baresip_disconnect_ends_its_panel_sessions(panel_env):
    _, _, stop = panel_env
    await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
    await wl.on_baresip_event("g1", _ev("CALL_RTPESTAB", param="audio"))
    await asyncio.sleep(0.01)
    wl.talkback.panel = "g1"
    wl.on_baresip_disconnect("g2")               # other panel: nothing happens
    await settle()
    assert wl.panel_calls
    wl.on_baresip_disconnect("g1")
    await settle()
    assert not wl.panel_calls
    stop.assert_awaited()


class TestConfigFile:
    def test_writes_all_values_atomically_and_keeps_comments(self):
        with open(CONFIG, "w") as f:
            f.write("# my notes\nVIDEO_FPS='15'\nOTHER=keep\nVIDEO_FPS='20'\n")
        os.chmod(CONFIG, 0o644)
        wl._store_config({"VIDEO_FPS": "10", "G1_PANEL_1_SIP": "sip:a@1.2.3.4"})
        text = open(CONFIG).read()
        assert text.startswith("# my notes\n") and "OTHER=keep" in text
        assert text.count("VIDEO_FPS='10'") == 2 and "VIDEO_FPS='20'" not in text
        assert "G1_PANEL_1_SIP='sip:a@1.2.3.4'" in text
        assert os.stat(CONFIG).st_mode & 0o777 == 0o600      # the API key lives here
        assert not [n for n in os.listdir(os.path.dirname(CONFIG)) if n.startswith(".config.env.")]

    def test_values_survive_the_round_trip(self):
        tricky = {"PROTECT_API_KEY": "a'b\\c", "UNIFI_RTSP_URL": "rtsp://h:7447/x?a=1&b=2"}
        wl._store_config(tricky)
        from dotenv import dotenv_values
        got = dotenv_values(CONFIG)
        assert {k: got[k] for k in tricky} == tricky


class TestValidation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("field,value", [
        ("PROTECT_HOST", "192.168.30.1:99999"), ("PROTECT_HOST", "console:0"),
        ("CALL_DURATION_SEC", "abc"), ("MAX_TALK_SEC", "--5"), ("VIDEO_CROP_TOP", "xyz"),
        ("G1_PANEL_1_SIP", "sip:a@1.2.3.4\tx"), ("G1_PANEL_1_SIP", "sip:a@1.2.3.4\nx=1"),
        ("G1_PANEL_1_SIP", "sip:@1.2.3.4"), ("G1_PANEL_1_SIP", "sip:a@"),
        ("G1_PANEL_2_SIP", "sip:b@1.2.3.4:70000"),
    ])
    async def test_invalid_input_is_rejected_not_replaced(self, client, field, value):
        before = dict(wl.cached_config)
        r = await client.post("/update-config", data=dict(FORM, **{field: value}),
                              follow_redirects=False)
        assert r.status_code == 303 and "Validation%20Failed" in r.headers["location"]
        assert wl.cached_config == before

    @pytest.mark.asyncio
    async def test_decimal_comma_and_sip_parameters_are_fine(self, client):
        with patch.object(wl, "async_restart_services", new=AsyncMock()):
            r = await client.post("/update-config", data=dict(
                FORM, VIDEO_CROP_TOP="0,2", G1_PANEL_1_SIP="sip:g1@192.168.1.21:5060;transport=tcp"),
                follow_redirects=False)
            await settle()
        assert "Validation" not in r.headers["location"]
        assert wl.cached_config["VIDEO_CROP_TOP"] == "0.20"

    @pytest.mark.asyncio
    async def test_camera_list_rejects_an_invalid_port(self, client):
        r = await client.post("/api/protect/cameras", data={"host": "1.2.3.4:99999", "api_key": "abcdefgh1"})
        assert r.status_code == 400


def test_broken_fps_in_the_config_file_does_not_break_the_status():
    wl.cached_config["VIDEO_FPS"] = "--5"
    try:
        with open(os.environ["GIRA_FEED_FILE"], "w") as f:
            f.write("fps=15.0\nspeed=1.00x\nframes=30\n")
        assert wl.read_feed_stats()["target"] == 15
    finally:
        wl.cached_config["VIDEO_FPS"] = "15"
        os.remove(os.environ["GIRA_FEED_FILE"])


def test_large_log_burst_is_delivered_completely():
    path = os.path.join(LOGS, "baresip_g2.log")
    with open(path, "w") as f:
        f.write("start\n")
    _, cur, _ = wl.read_service_log("baresip_g2")
    lines = [f"line {i:06d} " + "x" * 80 for i in range(6000)]       # ~550 KiB at once
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")
    got = []
    for _ in range(5):
        text, cur, _ = wl.read_service_log("baresip_g2", after_cursor=cur)
        if text:
            got += text.split("\n")
    assert got == lines                          # nothing skipped, nothing doubled


# ---------------------------------------------------------------- external review, phase 3
@pytest.mark.parametrize("vals,panel2,expected", [
    (("active", "active", "failed"), False, "online"),     # panel 2 unused: its baresip does not count
    (("active", "active", "failed"), True, "degraded"),
    (("failed", "failed", "active"), False, "offline"),
])
def test_system_status_ignores_an_unused_panel_2(vals, panel2, expected):
    assert wl._compute_system_status(*vals, panel2=panel2) == expected


@pytest.mark.asyncio
async def test_status_tells_whether_panel_2_is_configured(client):
    wl.cached_config["G1_PANEL_2_SIP"] = ""
    assert (await client.get("/api/status")).json()["panel2_configured"] is False
    wl.cached_config["G1_PANEL_2_SIP"] = "sip:p2@192.168.1.22"
    try:
        assert (await client.get("/api/status")).json()["panel2_configured"] is True
    finally:
        wl.cached_config["G1_PANEL_2_SIP"] = ""


class _Req:
    """Request stand-in for the log stream: connected for `polls` more messages."""
    def __init__(self, polls):
        self.polls = polls

    async def is_disconnected(self):
        self.polls -= 1
        return self.polls < 0


async def _stream(cursors=None, polls=0):
    with patch.object(wl, "SSE_POLL_INTERVAL", 0):
        resp = await wl.logs_stream(_Req(polls), cursors=json.dumps(cursors) if cursors else None)
        return [json.loads(chunk.removeprefix("data: ")) async for chunk in resp.body_iterator]


class TestLogStream:
    def _write(self, name, text, mode="w"):
        with open(os.path.join(LOGS, f"{name}.log"), mode) as f:
            f.write(text)

    @pytest.mark.asyncio
    async def test_first_message_is_complete_and_carries_cursors(self):
        self._write("bridge", "one\ntwo\n")
        msgs = await _stream()
        assert msgs[0]["full"] is True and msgs[0]["logs"]["bridge"] == "one\ntwo"
        assert msgs[0]["cursors"]["bridge"]

    @pytest.mark.asyncio
    async def test_reconnect_with_cursors_continues_seamlessly(self):
        self._write("bridge", "old 1\nold 2\n")
        cursors = (await _stream())[0]["cursors"]
        self._write("bridge", "new while the tab was hidden\n", mode="a")
        msg = (await _stream(cursors))[0]
        assert msg["full"] is False
        assert msg["logs"]["bridge"] == "new while the tab was hidden"   # no reload of old lines
        assert "bridge" not in msg["reset"]

    @pytest.mark.asyncio
    async def test_rotated_log_is_replaced_not_appended(self):
        self._write("bridge", "x\n" * 50)
        cursors = (await _stream())[0]["cursors"]
        self._write("bridge", "after rotation\n")          # shorter file = rotated / emptied
        msg = (await _stream(cursors))[0]
        assert "bridge" in msg["reset"] and msg["logs"]["bridge"] == "after rotation"

    @pytest.mark.asyncio
    async def test_later_messages_only_bring_new_lines(self):
        for name in wl.LOG_SERVICES:       # a missing log counts as reset on every poll
            self._write(name, "a\n")
        msgs = await _stream(polls=1)
        assert len(msgs) == 2 and msgs[1]["full"] is False and "logs" not in msgs[1]

    @pytest.mark.asyncio
    async def test_bad_cursors_mean_a_fresh_start(self):
        self._write("bridge", "a\n")
        with patch.object(wl, "SSE_POLL_INTERVAL", 0):
            resp = await wl.logs_stream(_Req(0), cursors="{broken")
            msg = json.loads((await anext(aiter(resp.body_iterator))).removeprefix("data: "))
        assert msg["full"] is True

    @pytest.mark.asyncio
    async def test_api_logs_reports_resets(self, client):
        self._write("bridge", "x\n" * 20)
        cur = (await client.get("/api/logs")).json()["cursors"]
        self._write("bridge", "y\n")
        d = (await client.get("/api/logs", params={"cursors": json.dumps(cur)})).json()
        assert "bridge" in d["reset"] and d["logs"]["bridge"] == "y"


class TestPages:
    @pytest.mark.asyncio
    async def test_dashboard_shows_the_size_and_gain_of_the_saved_settings(self, client):
        wl.cached_config.update({"VIDEO_PROFILE": "qvga", "TALKBACK_GAIN_DB": "3"})
        try:
            html = (await client.get("/")).text
        finally:
            wl.cached_config.update({"VIDEO_PROFILE": "vga", "TALKBACK_GAIN_DB": "0"})
        assert '<span id="vsize">320×240</span>' in html
        assert ">+3 dB</output>" in html

    @pytest.mark.asyncio
    async def test_logs_page_hands_its_read_positions_to_the_live_stream(self, client):
        with open(os.path.join(LOGS, "bridge.log"), "w") as f:
            f.write("hello </script><script>alert(1)</script>\n")
        html = (await client.get("/logs")).text
        block = html.split('id="logCursors">', 1)[1].split("</script>", 1)[0]
        assert json.loads(block)["bridge"]               # valid JSON with the cursor
        assert "<script>alert(1)" not in html            # log text stays escaped


# ---------------------------------------------------------------- CSRF protection
# Every state-changing route, the form it is posted with and the mock (attribute of
# the `actions` fixture) that records its effect.
CSRF_ROUTES = {
    "/update-config": (dict(FORM), "store_config"),
    "/api/protect/cameras": ({"host": "192.168.30.1", "api_key": "abcdefgh12345"}, "protect_client"),
    "/test-talkback": ({}, "test_tone"),
    "/test-ring": ({}, "trigger_sip_calls"),
    "/hangup": ({}, "hangup_all"),
    "/restart-system": ({}, "restart_services"),
}
# Read-only routes: a new GET route has to be checked (and added here) on purpose
READ_ONLY_ROUTES = {"/health", "/api/status", "/api/preview.jpg", "/", "/logs", "/api/logs",
                    "/api/logs/stream"}


@pytest_asyncio.fixture
async def actions(client):
    """Every side effect of the state-changing routes, replaced by mocks."""
    protect = MagicMock()
    protect.return_value.list_cameras = AsyncMock(return_value=[])
    protect.return_value.get_rtsp_url = AsyncMock(return_value="rtsp://192.168.30.1:7447/x")
    protect.return_value.close = AsyncMock()
    wl.protect_client = MagicMock()                   # /test-talkback needs a configured API
    with patch.object(wl, "_store_config") as store, \
         patch.object(wl, "ProtectClient", protect), \
         patch.object(wl.talkback, "test_tone", new=AsyncMock(return_value=True)) as tone, \
         patch.object(wl, "trigger_sip_calls", new=AsyncMock()) as trigger, \
         patch.object(wl, "_hangup_all", new=AsyncMock(return_value=[])) as hangup, \
         patch.object(wl, "async_restart_services", new=AsyncMock()) as restart:
        mocks = MagicMock(store_config=store, protect_client=protect, test_tone=tone,
                          trigger_sip_calls=trigger, hangup_all=hangup, restart_services=restart)

        async def post(route, headers):
            r = await client.post(route, data=CSRF_ROUTES[route][0], headers=headers,
                                  follow_redirects=False)
            await settle()                            # spawned work runs while still mocked
            return r
        mocks.post = post
        yield mocks


def _effects(actions) -> dict[str, bool]:
    return {name: getattr(actions, name).called for _, name in CSRF_ROUTES.values()}


class TestCsrf:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("route", sorted(CSRF_ROUTES))
    @pytest.mark.parametrize("headers", [
        {"origin": "http://evil.com"},
        {"origin": "null"},                            # sandboxed iframe, file:// page
        {"origin": "http://testserver.evil.com"},
        {"origin": "http://testserver:8080"},          # another service on the same host
        {"origin": "ftp://testserver"},
        {"origin": "http://https://testserver"},       # fooled the old string replace
        {"origin": "http://testserverhttp://"},
        {"origin": "http://[::1"},                     # unparsable
        {"sec-fetch-site": "cross-site"},              # browser without Origin on the request
        {"sec-fetch-site": "cross-site", "origin": "http://testserver"},
    ], ids=lambda h: ",".join(f"{k}={v}" for k, v in h.items()))
    async def test_foreign_request_is_refused_before_anything_happens(self, actions, route, headers):
        r = await actions.post(route, headers)
        assert r.status_code == 403
        assert not any(_effects(actions).values())
        assert not os.path.exists(CONFIG)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("route", sorted(CSRF_ROUTES))
    @pytest.mark.parametrize("headers", [
        {},                                            # curl, scripts: no Origin at all
        {"origin": "http://testserver"},
        {"origin": "http://testserver/"},
        {"origin": "HTTP://TestServer"},               # host names are case-insensitive
        {"origin": "https://testserver"},              # behind a TLS-terminating proxy
        {"origin": "http://testserver:80"},            # default port spelled out
        {"origin": "http://testserver", "sec-fetch-site": "same-origin"},
        {"sec-fetch-site": "same-origin"},
        {"sec-fetch-site": "none"},                    # typed into the address bar
    ], ids=lambda h: ",".join(f"{k}={v}" for k, v in h.items()) or "no-origin")
    async def test_dashboard_request_is_carried_out(self, actions, route, headers):
        r = await actions.post(route, headers)
        assert r.status_code != 403
        assert getattr(actions, CSRF_ROUTES[route][1]).called

    @pytest.mark.asyncio
    async def test_host_header_is_compared_case_insensitively_with_its_port(self, actions):
        r = await actions.post("/hangup", {"host": "Bridge.LAN:8080", "origin": "http://bridge.lan:8080"})
        assert r.status_code == 303
        r = await actions.post("/hangup", {"host": "bridge.lan:8080", "origin": "http://bridge.lan:8081"})
        assert r.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("host,ok", [
        ("192.168.1.10:5000", True), ("[fd00::1]:5000", True), ("raspberrypi:5000", True),
        ("Pi.local", True), ("bridge.lan:8080", True), ("pi.home.arpa", True),
        ("evil.example:5000", False),                  # DNS rebinding: the attacker's own name
        ("192.168.1.10.evil.example", False), ("local.evil.example", False),
        ("evil.example.", False),
    ])
    async def test_only_local_host_names_are_served(self, actions, client, host, ok):
        # same origin as far as the browser knows - the Host name itself gives it away
        r = await actions.post("/hangup", {"host": host, "origin": f"http://{host}"})
        assert (r.status_code == 303) is ok
        assert actions.hangup_all.called is ok
        for path in ("/", "/api/status", "/api/preview.jpg", "/logs"):   # reading, too
            r = await client.get(path, headers={"host": host})
            assert (r.status_code != 421) is ok, path

    def test_extra_host_names_come_from_the_environment(self):
        with patch.object(wl, "EXTRA_HOSTS", frozenset({"door.example.org"})):
            assert wl._local_host("Door.Example.org:5000")
            assert not wl._local_host("other.example.org")

    def test_every_state_changing_route_is_protected(self):
        """A new POST/PUT/PATCH/DELETE route without the CSRF check fails here, and so does
        a GET route nobody checked for side effects."""
        from fastapi.routing import APIRoute
        changing, read_only = set(), set()
        for route in wl.app.routes:
            if not isinstance(route, APIRoute):
                continue
            if route.methods & {"POST", "PUT", "PATCH", "DELETE"}:
                assert any(d.dependency is wl.require_same_origin for d in route.dependencies), \
                    f"{route.path} has no CSRF protection"
                changing.add(route.path)
            else:
                assert route.methods <= {"GET", "HEAD"}, route.path
                read_only.add(route.path)
        assert changing == set(CSRF_ROUTES)
        assert read_only == READ_ONLY_ROUTES


# ---------------------------------------------------------------- lifespan / shutdown
class FakeBaresip:
    """BaresipClient stand-in recording what the lifespan does with it."""
    instances: list["FakeBaresip"] = []

    def __init__(self, name, host, port, **kwargs):
        self.name, self.host, self.port, self.kwargs = name, host, port, kwargs
        self.connected = True
        self.started = self.stopped = False
        self.commands: list[str] = []
        self.panel_calls_at_stop = None
        self.log: list[str] = []
        FakeBaresip.instances.append(self)

    def start(self):
        self.started = True

    async def command(self, command, params="", **kw):
        self.commands.append(command)
        self.log.append(f"command {command}")
        return {"ok": True}

    async def stop(self):
        self.stopped = True
        self.log.append("stop")
        self.panel_calls_at_stop = dict(wl.panel_calls)
        # like the real client: a lost connection reports itself to the app
        self.kwargs["on_disconnect"](self.name)


@pytest_asyncio.fixture
async def lifespan_env():
    FakeBaresip.instances = []
    watchdog_started = asyncio.Event()

    async def fake_watchdog():
        watchdog_started.set()
        await asyncio.Event().wait()

    order: list[str] = []

    async def talkback_stop(panel=None):
        order.append("talkback.stop")

    with patch.object(wl, "BaresipClient", FakeBaresip), \
         patch.object(wl, "apply_protect_config", new=AsyncMock()) as apply, \
         patch.object(wl, "_shutdown_protect", new=AsyncMock()) as shutdown, \
         patch.object(wl, "stream_watchdog", fake_watchdog), \
         patch.object(wl.talkback, "stop", new=AsyncMock(side_effect=talkback_stop)) as stop:
        yield MagicMock(apply=apply, shutdown=shutdown, talkback_stop=stop, order=order,
                        watchdog_started=watchdog_started)


class TestLifespan:
    @pytest.mark.asyncio
    async def test_startup_wires_and_starts_both_baresip_clients(self, lifespan_env):
        async with wl.app.router.lifespan_context(wl.app):
            clients = FakeBaresip.instances
            assert [(c.name, c.host, c.port) for c in clients] == [
                ("g1", "127.0.0.1", 4444), ("g2", "127.0.0.1", 4445)]
            for c in clients:
                assert c.kwargs["on_event"] is wl.on_baresip_event
                assert c.kwargs["on_disconnect"] is wl.on_baresip_disconnect
                assert c.started and not c.stopped
            assert wl.baresip_clients == {"g1": clients[0], "g2": clients[1]}
            lifespan_env.apply.assert_awaited_once()
            await asyncio.wait_for(lifespan_env.watchdog_started.wait(), 1)
            watchdog = [t for t in wl._bg_tasks if t.get_coro().__name__ == "fake_watchdog"]
            assert len(watchdog) == 1
        await settle()
        assert watchdog[0].cancelled()
        assert not wl.baresip_clients

    @pytest.mark.asyncio
    async def test_shutdown_during_a_ring_hangs_up_and_stops_in_order(self, lifespan_env):
        async with wl.app.router.lifespan_context(wl.app):
            clients = FakeBaresip.instances
            wl.active_session = MagicMock(state="ringing", answered_by=None)
            # a camera view is open on panel 1 when the bridge stops
            wl.panel_calls["c1"] = {"instance": "g1", "audio": True, "gen": 0, "tasks": []}
            wl.talkback.panel = "g1"
        for c in clients:
            assert c.commands == ["hangupall"]         # no panel is left ringing
            assert c.stopped and c.log[-1] == "stop"
            # cleared before stopping: on_disconnect found no session to clean up
            assert c.panel_calls_at_stop == {}
        lifespan_env.talkback_stop.assert_awaited()
        lifespan_env.shutdown.assert_awaited_once()
        await settle()
        # only the shutdown's own stop: no cleanup of the panel session was spawned
        assert lifespan_env.order == ["talkback.stop"]
        assert not wl.baresip_clients and not wl.panel_calls

    @pytest.mark.asyncio
    async def test_shutdown_ends_a_session_opened_on_a_panel(self, lifespan_env):
        async with wl.app.router.lifespan_context(wl.app):
            clients = FakeBaresip.instances
            wl.panel_calls["c1"] = {"instance": "g1", "audio": False, "gen": 0, "tasks": []}
        # otherwise the camera view runs on in baresip without its time limit
        assert all(c.commands == ["hangupall"] for c in clients)

    @pytest.mark.asyncio
    async def test_shutdown_without_a_call_sends_no_hangup(self, lifespan_env):
        async with wl.app.router.lifespan_context(wl.app):
            clients = FakeBaresip.instances
        assert all(c.commands == [] and c.stopped for c in clients)
        lifespan_env.talkback_stop.assert_awaited()
        assert not wl.baresip_clients


# ---------------------------------------------------------------- stream watchdog
async def _wait_for(predicate, timeout=1.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.002)


@pytest_asyncio.fixture
async def watchdog():
    """stream_watchdog running every millisecond with refresh_stream_url mocked."""
    with patch.object(wl, "STREAM_CHECK_INTERVAL", 0.001), \
         patch.object(wl, "refresh_stream_url", new=AsyncMock(return_value=False)) as refresh:
        task = asyncio.create_task(wl.stream_watchdog())
        try:
            yield refresh
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


class TestStreamWatchdog:
    @pytest.mark.asyncio
    async def test_stale_feed_checks_the_stream_link(self, watchdog):
        await _wait_for(lambda: watchdog.await_count >= 2)

    @pytest.mark.asyncio
    async def test_live_feed_is_left_alone(self, watchdog):
        with open(os.environ["GIRA_FEED_FILE"], "w") as f:
            f.write("fps=15.0\nspeed=1.00x\nframes=30\n")
        watchdog.reset_mock()
        await asyncio.sleep(0.03)
        watchdog.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_check_while_a_ring_call_runs(self, watchdog):
        await wl.call_lock.acquire()
        try:
            await asyncio.sleep(0.005)                 # a check already running may finish
            watchdog.reset_mock()
            await asyncio.sleep(0.03)
            watchdog.assert_not_awaited()              # a restart would cut the call's video
        finally:
            wl.call_lock.release()
        await _wait_for(lambda: watchdog.await_count >= 1)

    @pytest.mark.asyncio
    async def test_no_check_while_a_panel_session_runs(self, panel_env, watchdog):
        await wl.on_baresip_event("g1", _ev("CALL_INCOMING"))
        await asyncio.sleep(0.005)
        watchdog.reset_mock()
        await asyncio.sleep(0.03)
        watchdog.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failing_check_is_logged_and_retried(self, watchdog, caplog):
        watchdog.side_effect = [RuntimeError("protect exploded"), False, False]
        watchdog.reset_mock(return_value=False)
        await _wait_for(lambda: watchdog.await_count >= 3)
        assert "stream watchdog failed" in caplog.text and "protect exploded" in caplog.text
