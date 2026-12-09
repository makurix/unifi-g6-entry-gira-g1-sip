"""
Integration test against REAL baresip binaries (no mocks).

Starts two baresip instances on localhost:
  - "bridge": rendered from app/baresip.conf.template, but with a fake video
    source and a wav file instead of v4l2/ALSA (no hardware needed)
  - "panel":  simulates a Gira G1 (manual answer, H.264 decode)
and drives them with the real BaresipClient + RingSession.

Run:  python tests/integration_baresip.py      (needs baresip with
      account,menu,avcodec,ctrl_tcp,g711,fakevideo,aufile modules)
"""
import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
from baresip_ctrl import BaresipClient
from call_manager import Panel, RingSession

BARESIP = os.getenv("BARESIP_BIN", shutil.which("baresip") or "/usr/local/bin/baresip")
MODULE_PATH = os.getenv("BARESIP_MODULES", "/usr/local/lib/baresip/modules")
# ring.wav comes with baresip: PREFIX/share/baresip next to PREFIX/bin/baresip
WAV = os.getenv("BARESIP_WAV") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(BARESIP))), "share", "baresip", "ring.wav")
REQUIRED_MODULES = ("account", "menu", "avcodec", "ctrl_tcp", "g711", "fakevideo", "aufile")
BRIDGE_CTRL, PANEL_CTRL = 14444, 14450
def _lan_ip():
    import ipaddress
    import socket
    sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # UDP connect() only selects the route and source address, no packet is sent;
        # 192.0.2.0/24 is TEST-NET-1 (never a real host). Needs a default route.
        sk.connect(("192.0.2.123", 9))
        ip = sk.getsockname()[0]
    except OSError as e:
        sys.exit(f"cannot determine the LAN IP ({e}); set TEST_LAN_IP")
    finally:
        sk.close()
    if ipaddress.ip_address(ip).is_loopback or ipaddress.ip_address(ip).is_unspecified:
        sys.exit(f"LAN IP detection returned {ip}; set TEST_LAN_IP to a non-loopback address")
    return ip


# baresip ignores the loopback interface for SIP, so use the LAN address
LAN_IP = os.getenv("TEST_LAN_IP") or _lan_ip()
PANEL_URI = f"sip:g1@{LAN_IP}:15070"


def render_bridge(dirpath):
    tpl = open(os.path.join(HERE, "..", "app", "baresip.conf.template")).read()
    conf = (tpl.replace("@SIP_PORT@", "15060").replace("@CTRL_PORT@", str(BRIDGE_CTRL))
               .replace("@VIDEO_DEV@", "/dev/null").replace("@MODULE_PATH@", MODULE_PATH)
               .replace("@INSTANCE@", "test").replace("@VIDEO_FPS@", "15")
               .replace("@RTP_PORTS@", "10000-10099")
               .replace("@AUDIO_PLAYER@", "alsa,null")
               .replace("@VIDEO_SIZE@", "640x480").replace("@VIDEO_BITRATE@", "512000"))
    # hardware -> fakes
    conf = (conf.replace("audio_source\t\talsa,multimic", f"audio_source\t\taufile,{WAV}")
                .replace("audio_player\t\talsa,null", "audio_player\t\taufile,/dev/null")
                .replace("audio_alert\t\talsa,null", "audio_alert\t\taufile,/dev/null")
                .replace("video_source\t\tv4l2,/dev/null", "video_source\t\tfakevideo,nil")
                .replace("module\t\t\talsa.so", "module\t\t\taufile.so")
                .replace("module\t\t\tv4l2.so", "module\t\t\tfakevideo.so"))
    assert "fakevideo,nil" in conf and "aufile," in conf, "template replacement failed"
    open(os.path.join(dirpath, "config"), "w").write(conf)
    open(os.path.join(dirpath, "accounts"), "w").write(accounts_line() + "\n")


def accounts_line() -> str:
    """The account line exactly as scripts/start_baresip.sh writes it."""
    script = open(os.path.join(HERE, "..", "scripts", "start_baresip.sh")).read()
    m = re.search(r"<<ACC\n(.*?)\nACC\n", script, re.S)
    assert m, "accounts heredoc not found in start_baresip.sh"
    line = m.group(1).replace("${LOCAL_SIP_USER}", "unifi_doorbell")
    assert "${" not in line, f"unrendered variable in {line!r}"
    return line


def render_panel(dirpath):
    conf = f"""module_path {MODULE_PATH}
sip_listen 0.0.0.0:15070
audio_source aufile,{WAV}
audio_player aufile,/dev/null
audio_codec PCMU/8000/1
video_source fakevideo,nil
video_display fakevideo,nil
module g711.so
module aufile.so
module fakevideo.so
module avcodec.so
module_app account.so
module_app menu.so
module_app ctrl_tcp.so
ctrl_tcp_listen 127.0.0.1:{PANEL_CTRL}
"""
    open(os.path.join(dirpath, "config"), "w").write(conf)
    open(os.path.join(dirpath, "accounts"), "w").write(
        f"<sip:g1@{LAN_IP}:15070>;regint=0;pubint=0;answermode=manual\n")


class PanelSim:
    """Plays the Gira G1: reacts to an incoming call according to a script."""

    def __init__(self, mode):
        self.mode = mode          # answer | ignore | reject
        self.client = BaresipClient("panel", "127.0.0.1", PANEL_CTRL, on_event=self.on_event)
        self.events = []
        self._tasks = set()

    async def on_event(self, name, msg):
        if msg.get("class") != "call":
            return
        self.events.append(msg.get("type"))
        if msg.get("type") == "CALL_INCOMING":
            t = asyncio.create_task(self.react())
            self._tasks.add(t)

    async def react(self):
        await asyncio.sleep(1.0)
        if self.mode == "answer":
            await self.client.command("accept")
            await asyncio.sleep(3.0)
            await self.client.command("hangup")
        elif self.mode == "reject":
            await self.client.command("hangup")


async def scenario(mode, ring_timeout=4, max_talk=20):
    bridge_events = []
    session_holder = {}

    def on_bridge_event(name, msg):
        if msg.get("class") == "call":
            bridge_events.append((msg.get("type"), msg.get("param", "")))
        s = session_holder.get("s")
        if s:
            s.push_event("g1", msg)

    bridge = BaresipClient("g1", "127.0.0.1", BRIDGE_CTRL, on_event=on_bridge_event)
    panel = PanelSim(mode)
    bridge.start()
    panel.client.start()
    assert await bridge.wait_connected(10), "bridge ctrl_tcp not reachable"
    assert await panel.client.wait_connected(10), "panel ctrl_tcp not reachable"

    s = RingSession([Panel("g1", PANEL_URI, bridge)], ring_timeout, max_talk)
    session_holder["s"] = s
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    result = await s.run()
    elapsed = loop.time() - t0
    await asyncio.sleep(0.5)
    await bridge.stop()
    await panel.client.stop()
    return result, elapsed, bridge_events, panel.events


async def ring_again_scenario():
    """Visitor rings again while the panel still rings: the panel must get a fresh
    call (new ringtone), and closing the old call must not end the session."""
    session_holder = {}

    def on_bridge_event(name, msg):
        s = session_holder.get("s")
        if s:
            s.push_event("g1", msg)

    bridge = BaresipClient("g1", "127.0.0.1", BRIDGE_CTRL, on_event=on_bridge_event)
    panel = PanelSim("ignore")
    bridge.start()
    panel.client.start()
    assert await bridge.wait_connected(10) and await panel.client.wait_connected(10)
    s = RingSession([Panel("g1", PANEL_URI, bridge)], 5, 20)
    session_holder["s"] = s
    loop = asyncio.get_running_loop()

    async def press_again():
        await asyncio.sleep(3.5)
        return s.ring_again()

    t0 = loop.time()
    pressed = asyncio.create_task(press_again())
    result = await s.run()
    elapsed = loop.time() - t0
    await asyncio.sleep(0.5)
    await bridge.stop()
    await panel.client.stop()
    incoming = panel.events.count("CALL_INCOMING")
    # baresip's answer to "dialdir" names the call: the first call must be known as
    # finished, so its late events can never be mistaken for the new call's
    tracked = len(s._old_ids)
    print(f"[ring again] outcome={result.outcome} rings={result.rings} elapsed={elapsed:.1f}s "
          f"panel incoming calls={incoming} call ids tracked={tracked}")
    return (pressed.result() and result.outcome == "timeout" and result.rings == 2
            and incoming == 2 and elapsed >= 8.4 and tracked >= 1)


def touch_feed(path):
    """Pretend FFmpeg delivers the camera picture (the app checks the age of this file)."""
    with open(path, "w") as f:
        f.write("fps=15.0\nspeed=1.00x\nframes=30\n")


async def app_scenario(tmp):
    """Dashboard "Test ring" while the camera stream is down: the panel must still
    ring and be answered - as an audio call (video=inactive)."""
    import json
    from http.client import HTTPConnection
    cfg = os.path.join(tmp, "config.env")
    with open(cfg, "w") as f:
        f.write(f"G1_PANEL_1_SIP='{PANEL_URI}'\nG1_PANEL_2_SIP=''\n"
                f"BARESIP_1_CTRL='127.0.0.1:{BRIDGE_CTRL}'\nBARESIP_2_CTRL='127.0.0.1:1'\n"
                "CALL_DURATION_SEC='8'\n")
    env = dict(os.environ, GIRA_CONFIG_FILE=cfg, GIRA_LOG_DIR=tmp,
               GIRA_FEED_FILE=os.path.join(tmp, "no-feed.stats"))
    log = open(os.path.join(tmp, "app.log"), "w")
    uv = subprocess.Popen([sys.executable, "-m", "uvicorn", "bridge:app", "--port", "15000"],
                          cwd=os.path.join(HERE, "..", "app"), env=env, stdout=log,
                          stderr=subprocess.STDOUT)
    panel = PanelSim("answer")
    panel.client.start()
    try:
        await panel.client.wait_connected(10)
        await asyncio.sleep(3)

        def http(method, path):
            conn = HTTPConnection("127.0.0.1", 15000, timeout=5)
            conn.request(method, path)
            r = conn.getresponse()
            body = r.read()
            conn.close()
            return r.status, body

        health = http("GET", "/health")[0]
        gone = http("POST", "/webhook")[0]
        ring = http("POST", "/test-ring")[0]
        status = {}
        for _ in range(30):
            await asyncio.sleep(0.5)
            status = json.loads(http("GET", "/api/status")[1])
            if status.get("last_ring"):
                break
        lr = status.get("last_ring") or {}
        print(f"[app] health={health} webhook={gone} test-ring={ring} last_ring={lr} "
              f"pi={ {k: status.get('pi', {}).get(k) for k in ('cpu', 'core_max', 'mem_pct')} }")
        return (health == 200 and gone == 404 and ring == 303 and lr.get("outcome") == "answered"
                and lr.get("answered_by") == "g1" and lr.get("video") is False
                and status.get("pi", {}).get("cores", 0) >= 1)
    finally:
        await panel.client.stop()
        uv.terminate()
        uv.wait(5)
        log.close()


async def stuck_scenario(bridge_proc):
    """Baresip hangs (stopped process): the session must report it instead of waiting forever."""
    import signal
    bridge = BaresipClient("g1", "127.0.0.1", BRIDGE_CTRL, command_timeout=1.5)
    bridge.start()
    assert await bridge.wait_connected(10)
    s = RingSession([Panel("g1", PANEL_URI, bridge)], 2, 5)
    task = asyncio.create_task(s.run())
    await asyncio.sleep(1.0)
    bridge_proc.send_signal(signal.SIGSTOP)
    try:
        result = await asyncio.wait_for(task, 15)
    finally:
        bridge_proc.send_signal(signal.SIGCONT)
    await asyncio.sleep(1.0)
    with contextlib.suppress(Exception):
        await bridge.command("hangupall")
    await bridge.stop()
    print(f"[stuck] outcome={result.outcome} unresponsive={result.unresponsive}")
    return result.unresponsive == ["g1"]


async def protect_scenario(tmp):
    """Ring via fake Protect event stream -> panel answers -> talkback Opus RTP reaches 'door'."""
    import json
    import socket
    import urllib.request
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.setblocking(False)
    tb_port = udp.getsockname()[1]
    fp_log = open(os.path.join(tmp, "fake_protect.log"), "w")
    fp = subprocess.Popen([sys.executable, "-m", "uvicorn", "fake_protect:app", "--port", "18443"],
                          cwd=HERE, stdout=fp_log, stderr=subprocess.STDOUT,
                          env=dict(os.environ, TALKBACK_PORT=str(tb_port), RING_DELAY="3"))
    cfg = os.path.join(tmp, "config2.env")
    with open(cfg, "w") as f:
        f.write(f"G1_PANEL_1_SIP='{PANEL_URI}'\nG1_PANEL_2_SIP=''\n"
                f"BARESIP_1_CTRL='127.0.0.1:{BRIDGE_CTRL}'\nBARESIP_2_CTRL='127.0.0.1:1'\n"
                "PROTECT_HOST='127.0.0.1:18443'\nPROTECT_API_KEY='testkey12345'\n"
                "PROTECT_CAMERA_ID='aaaaaaaaaaaa'\nCALL_DURATION_SEC='8'\n")
    feed = os.path.join(tmp, "feed.stats")
    touch_feed(feed)
    env = dict(os.environ, GIRA_CONFIG_FILE=cfg, GIRA_LOG_DIR=tmp, GIRA_PROTECT_SCHEME="http",
               GIRA_FEED_FILE=feed,
               GIRA_TALKBACK_INPUT="-re -f lavfi -i sine=frequency=600:sample_rate=8000")
    log = open(os.path.join(tmp, "app2.log"), "w")
    uv = subprocess.Popen([sys.executable, "-m", "uvicorn", "bridge:app", "--port", "15001"],
                          cwd=os.path.join(HERE, "..", "app"), env=env, stdout=log,
                          stderr=subprocess.STDOUT)
    panel = PanelSim("answer")
    panel.client.start()
    packets = 0
    status = {}
    try:
        await panel.client.wait_connected(10)
        for _ in range(60):                       # ring comes ~3 s after the WS connects
            await asyncio.sleep(0.25)
            touch_feed(feed)
            try:
                while True:
                    udp.recv(2048)
                    packets += 1
            except BlockingIOError:
                pass
            try:
                with urllib.request.urlopen("http://127.0.0.1:15001/api/status", timeout=5) as r:
                    status = json.loads(r.read())
            except OSError:
                continue                          # app still starting
            if status.get("last_ring"):
                break
        print(f"[protect] events={status.get('protect', {}).get('events')} "
              f"last_ring={status.get('last_ring')} talkback_rtp_packets={packets} "
              f"panel events={panel.events}")
        lr = status.get("last_ring") or {}
        return lr.get("outcome") == "answered" and lr.get("video") is True and packets >= 20
    finally:
        await panel.client.stop()
        uv.terminate()
        fp.terminate()
        uv.wait(5)
        fp.wait(5)
        log.close()
        fp_log.close()
        udp.close()


async def panel_call_scenario(tmp):
    """Sessions opened on the panel: a camera view must not open the door speaker,
    a call with audio must (talkback RTP reaches the 'door') and close it again."""
    import json
    import socket
    import urllib.request
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.setblocking(False)
    fp_log = open(os.path.join(tmp, "fake_protect3.log"), "w")
    fp = subprocess.Popen([sys.executable, "-m", "uvicorn", "fake_protect:app", "--port", "18444"],
                          cwd=HERE, stdout=fp_log, stderr=subprocess.STDOUT,
                          env=dict(os.environ, TALKBACK_PORT=str(udp.getsockname()[1]),
                                   RING_DELAY="3600"))
    cfg = os.path.join(tmp, "config3.env")
    with open(cfg, "w") as f:
        f.write(f"G1_PANEL_1_SIP='{PANEL_URI}'\nG1_PANEL_2_SIP=''\n"
                f"BARESIP_1_CTRL='127.0.0.1:{BRIDGE_CTRL}'\nBARESIP_2_CTRL='127.0.0.1:1'\n"
                "PROTECT_HOST='127.0.0.1:18444'\nPROTECT_API_KEY='testkey12345'\n"
                "PROTECT_CAMERA_ID='aaaaaaaaaaaa'\n")
    env = dict(os.environ, GIRA_CONFIG_FILE=cfg, GIRA_LOG_DIR=tmp, GIRA_PROTECT_SCHEME="http",
               GIRA_FEED_FILE=os.path.join(tmp, "feed.stats"),
               GIRA_TALKBACK_INPUT="-re -f lavfi -i sine=frequency=600:sample_rate=8000")
    log = open(os.path.join(tmp, "app3.log"), "w")
    uv = subprocess.Popen([sys.executable, "-m", "uvicorn", "bridge:app", "--port", "15002"],
                          cwd=os.path.join(HERE, "..", "app"), env=env, stdout=log,
                          stderr=subprocess.STDOUT)
    panel = BaresipClient("panel", "127.0.0.1", PANEL_CTRL)
    panel.start()
    door = f"sip:unifi_doorbell@{LAN_IP}:15060"

    def status():
        with urllib.request.urlopen("http://127.0.0.1:15002/api/status", timeout=5) as r:
            return json.loads(r.read())

    def drain():
        n = 0
        try:
            while True:
                udp.recv(2048)
                n += 1
        except BlockingIOError:
            return n

    async def session(params, seconds):
        await panel.command("dialdir", f"{door} {params}")
        await asyncio.sleep(seconds)
        during = status()
        await panel.command("hangupall")
        await asyncio.sleep(1.5)
        return during, drain(), status()

    try:
        assert await panel.wait_connected(10)
        await asyncio.sleep(4)                    # app start + ctrl connect
        view, view_rtp, after_view = await session("audio=inactive video=recvonly", 3)
        talk, talk_rtp, after_talk = await session("audio=sendrecv video=recvonly", 4)
        print(f"[panel] camera view: call={view['call']} talkback_rtp={view_rtp} "
              f"-> {after_view['call']['state']}\n"
              f"        call the door: call={talk['call']} talkback={talk['talkback']['state']} "
              f"talkback_rtp={talk_rtp} -> {after_talk['call']['state']}/"
              f"{after_talk['talkback']['state']}")
        return (view["call"].get("state") == "panel" and view["call"].get("audio") is False
                and view_rtp == 0 and after_view["call"]["state"] == "idle"
                and talk["call"].get("audio") is True and talk["talkback"]["state"] == "active"
                and talk_rtp >= 20 and after_talk["call"]["state"] == "idle"
                and after_talk["talkback"]["state"] == "idle")
    finally:
        await panel.stop()
        uv.terminate()
        fp.kill()                 # its event stream sleeps until the (never coming) ring
        uv.wait(5)
        fp.wait(5)
        log.close()
        fp_log.close()
        udp.close()


def preflight():
    """Fail fast with a clear message instead of timeouts when the setup is incomplete."""
    problems = []
    if not (os.path.isfile(BARESIP) and os.access(BARESIP, os.X_OK)):
        problems.append(f"baresip binary not found: {BARESIP} (set BARESIP_BIN)")
    missing = [m for m in REQUIRED_MODULES
               if not os.path.isfile(os.path.join(MODULE_PATH, f"{m}.so"))]
    if missing:
        problems.append(f"baresip modules missing in {MODULE_PATH}: {', '.join(missing)} "
                        "(set BARESIP_MODULES)")
    if not os.path.isfile(WAV):
        problems.append(f"audio file not found: {WAV} (set BARESIP_WAV)")
    if not shutil.which("ffmpeg"):
        problems.append("ffmpeg not on PATH")
    for p in problems:
        print(f"[setup] {p}", file=sys.stderr)
    return not problems


async def main():
    if not preflight():
        print("RESULT: FAIL setup")
        return 2
    tmp = tempfile.mkdtemp(prefix="gira-it-")
    print(f"baresip={BARESIP} modules={MODULE_PATH} lan_ip={LAN_IP} logs={tmp}", flush=True)
    bdir, pdir = os.path.join(tmp, "bridge"), os.path.join(tmp, "panel")
    os.makedirs(bdir)
    os.makedirs(pdir)
    render_bridge(bdir)
    render_panel(pdir)
    blog, plog = open(os.path.join(tmp, "bridge.log"), "w"), open(os.path.join(tmp, "panel.log"), "w")
    # cwd=tmp: the aufile player drops its speaker.wav there instead of into the project
    procs = [subprocess.Popen([BARESIP, "-v", "-f", bdir], stdout=blog, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, cwd=tmp),
             subprocess.Popen([BARESIP, "-v", "-s", "-f", pdir], stdout=plog, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, cwd=tmp)]
    failures = []
    try:
        await asyncio.sleep(1.5)

        r, el, be, pe = await scenario("answer")
        print(f"[answer] outcome={r.outcome} by={r.answered_by} talk={r.duration_sec}s "
              f"setup={r.setup_ms}ms elapsed={el:.1f}s\n   bridge events={be}\n   panel events={pe}")
        if not (r.outcome == "answered" and r.answered_by == "g1"):
            failures.append("answer")

        r, el, be, pe = await scenario("ignore", ring_timeout=3)
        print(f"[ignore] outcome={r.outcome} elapsed={el:.1f}s panel events={pe}")
        if not (r.outcome == "timeout" and 2.5 < el < 5 and "CALL_CLOSED" in pe):
            failures.append("ignore")

        ok = await app_scenario(tmp)
        if not ok:
            failures.append("app test ring without camera picture")

        ok = await protect_scenario(tmp)
        if not ok:
            failures.append("protect ring + talkback")

        if not await ring_again_scenario():
            failures.append("ring again while ringing")

        if not await panel_call_scenario(tmp):
            failures.append("sessions opened on the panel")

        if not await stuck_scenario(procs[0]):
            failures.append("stuck baresip detection")

        r, el, be, pe = await scenario("reject", ring_timeout=10)
        print(f"[reject] outcome={r.outcome} elapsed={el:.1f}s bridge events={be}")
        if not (r.outcome == "rejected" and el < 4):
            failures.append("reject")
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(5)
        blog.close()
        plog.close()

    plog_text = open(os.path.join(tmp, "panel.log")).read()
    blog_text = open(os.path.join(tmp, "bridge.log")).read()
    # Only SIP messages sent *by the bridge* (source port 15060) count: the simulated panel
    # offers every codec it has when it calls the bridge itself.
    rtpmaps, from_bridge = [], False
    for line in plog_text.splitlines():
        if line.startswith(("UDP ", "TCP ")) and " -> " in line:
            from_bridge = line.split()[1].endswith(":15060")
        elif from_bridge and line.startswith("a=rtpmap"):
            rtpmaps.append(line)
    assert rtpmaps, "panel log contains no SDP sent by the bridge (SIP trace)"
    for needle, label in (("H265", "bridge offers no H.265"), ("PCMA", "bridge offers no PCMA")):
        offered = any(needle in line for line in rtpmaps)
        print(f"[check] {label}: {'OK' if not offered else 'STILL OFFERED'}")
        if offered:
            failures.append(label)
    # display name: baresip only takes it from '"Name" <sip:...>' (seen in the INVITE's From)
    for needle, text, label in (('From: "Doorbell" <sip:unifi_doorbell@', plog_text,
                                 "bridge sends its display name"),
                                ("H264", plog_text, "panel negotiated H264"),
                                ("PCMU", plog_text, "panel negotiated PCMU"),
                                ("rtp_timeout" if False else "Enable RTP timeout", blog_text,
                                 "bridge armed RTP timeout")):
        ok = needle in text
        print(f"[check] {label}: {'OK' if ok else 'MISSING'}")
        if not ok:
            failures.append(label)
    print(f"logs: {tmp}")
    if "ctrl_tcp" not in blog_text:
        print("[warn] ctrl_tcp not mentioned in bridge log")
    print("RESULT:", "FAIL " + ", ".join(failures) if failures else "ALL OK")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
