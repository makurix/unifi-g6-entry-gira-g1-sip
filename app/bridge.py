"""
UniFi (G6 Entry) -> Gira G1 SIP video bridge

FastAPI app: listens for ring events on the UniFi Protect API, rings the
Gira G1 panels through two baresip instances (ctrl_tcp), serves the dashboard
and controls the other processes through supervisord.
"""
import asyncio
import contextlib
import http.client
import ipaddress
import json
import logging
import os
import re
import shlex
import socket
import subprocess
import tempfile
import threading
import time
import xmlrpc.client
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator

from baresip_ctrl import BaresipClient
from call_manager import Panel, RingSession, session_time_limit
from protect_api import ProtectClient, ProtectError, RingListener
from settings import CONFIG_FILE, STREAM_QUALITIES, VERSION, VIDEO_LAYOUTS, VIDEO_PROFILES
from settings import load as load_config
from sysstats import SysStats
from talkback import Talkback

# -------------------------------------------------------------------
# Paths & constants
# -------------------------------------------------------------------
APP_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.getenv("GIRA_LOG_DIR", "/run/gira/logs")
SUPERVISOR_CONF = os.getenv("GIRA_SUPERVISOR_CONF", "/etc/supervisor/gira.conf")
SUPERVISOR_SOCK = os.getenv("GIRA_SUPERVISOR_SOCK", "/run/supervisor/supervisor.sock")
PREVIEW_DEVICE = os.getenv("GIRA_PREVIEW_DEVICE", "/dev/video98")
PREVIEW_MAX_AGE = 1.5   # s - several dashboards polling share one grab
FEED_FILE = os.getenv("GIRA_FEED_FILE", "/run/gira/feed.stats")
STALE_SEC = 10     # FFmpeg updates the feed stats every 2 s


def _fresh(path: str) -> bool:
    try:
        return time.time() - os.path.getmtime(path) < STALE_SEC
    except OSError:
        return False


def read_feed_stats() -> dict | None:
    """Current frame rate/speed of the video FFmpeg feeds to the panels, or None."""
    if not _fresh(FEED_FILE):
        return None
    try:
        with open(FEED_FILE) as f:
            kv = dict(line.strip().split("=", 1) for line in f if "=" in line)
        fps = float(kv.get("fps", "0"))
        speed = kv.get("speed", "")
        speed_f = float(speed.rstrip("x")) if speed.rstrip("x").replace(".", "", 1).isdigit() else None
    except (OSError, ValueError):
        return None
    target = _int_cfg("VIDEO_FPS", 15)
    # Only the delivered frame rate counts. FFmpeg's "speed" is an average since
    # start (incl. the RTSP connect time), so a live stream sits slightly below 1.0x.
    slow = fps < target * 0.8
    return {"fps": fps, "speed": speed_f, "target": target, "slow": slow}

RING_MIN_INTERVAL = 3           # s - presses this close after a finished ring are ignored
STREAM_CHECK_INTERVAL = 30      # s - how often a dead camera stream is re-checked
STATUS_CACHE_TTL = 2.0
SSE_POLL_INTERVAL = 3.0
LOG_TAIL_BYTES = 256 * 1024
ALLOWED_SERVICES = frozenset({"ffmpeg_loopback", "baresip_g1", "baresip_g2", "bridge"})
LOG_SERVICES = ["bridge", "ffmpeg_loopback", "baresip_g1", "baresip_g2"]
LOG_KEYS = ["bridge", "ffmpeg", "baresip_g1", "baresip_g2"]
VIDEO_FPS_CHOICES = (10, 15, 20, 25, 30)

# -------------------------------------------------------------------
# Logging
# -------------------------------------------------------------------
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("gira-bridge")
# httpx logs every request at INFO: one line per Protect check, for days during an outage
logging.getLogger("httpx").setLevel(logging.WARNING)

# -------------------------------------------------------------------
# Global state
# -------------------------------------------------------------------
call_lock = asyncio.Lock()
cached_config: dict = {}
last_ring_result: dict = {}
_status_cache: tuple[float, dict] | None = None
_status_gen = 0
baresip_clients: dict[str, BaresipClient] = {}
active_session: RingSession | None = None
_bg_tasks: set[asyncio.Task] = set()
protect_client: ProtectClient | None = None
ring_listener: RingListener | None = None
_protect_sig: tuple = ()
talkback = Talkback()
sysstats = SysStats(os.path.dirname(CONFIG_FILE) or "/data")
last_ring_time: float = 0
PROTECT_SCHEME = os.getenv("GIRA_PROTECT_SCHEME", "https")   # tests use http/ws


def spawn(coro) -> asyncio.Task:
    """create_task that keeps a reference (otherwise the GC may drop the task)."""
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


def _apply_log_level():
    lvl = logging.DEBUG if cached_config.get("DEBUG_LOGGING") == "true" else logging.INFO
    for name in ("gira-bridge", "gira-bridge.call", "gira-bridge.ctrl",
                 "gira-bridge.protect", "gira-bridge.talkback"):
        logging.getLogger(name).setLevel(lvl)


def load_config_to_cache():
    global cached_config
    cached_config = load_config()
    _apply_log_level()


def _int_cfg(key: str, fallback: int) -> int:
    try:
        return int(cached_config.get(key, fallback))
    except (TypeError, ValueError):
        logger.error("Invalid %s in config, using %s", key, fallback)
        return fallback


def _hostport(value: str, default_port: int) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    try:
        return (host or "127.0.0.1"), int(port)
    except ValueError:
        return value or "127.0.0.1", default_port


load_config_to_cache()

templates = Jinja2Templates(directory=os.path.join(APP_DIR, "templates"))


# -------------------------------------------------------------------
# Baresip event routing
# -------------------------------------------------------------------
async def on_baresip_event(instance: str, msg: dict):
    if msg.get("class") == "call":
        logger.debug("%s event %s dir=%s peer=%s param=%s", instance, msg.get("type"),
                     msg.get("direction"), msg.get("peeruri"), msg.get("param"))
        if msg.get("direction") == "incoming":
            await on_panel_call_event(instance, msg)
    session = active_session
    if session is not None:
        session.push_event(instance, msg)


# -------------------------------------------------------------------
# Sessions opened on a panel: camera view (video only) or "call the door"
# (video + audio). Baresip answers them by itself; the bridge adds the
# talk-back to the door speaker and a time limit.
# -------------------------------------------------------------------
PANEL_SESSION_MAX_SEC = 600          # hard limit, also for a forgotten camera view
panel_calls: dict[str, dict] = {}    # call id -> {"instance", "audio", "tasks"}


def panel_session() -> dict | None:
    """The running panel session (if any) for the dashboard."""
    for call_id, call in list(panel_calls.items()):
        client = baresip_clients.get(call["instance"])
        if client is None or not client.connected or client.generation != call["gen"]:
            spawn(_close_panel_call(call_id))      # baresip restarted: no CALL_CLOSED will come
            continue
        return {"instance": call["instance"], "audio": call["audio"]}
    return None


async def _close_panel_call(call_id: str) -> None:
    call = panel_calls.pop(call_id, None)
    if call is None:
        return
    me = asyncio.current_task()
    for task in call["tasks"]:
        if task is not me:
            task.cancel()
    # during a ring call the door speaker belongs to the panel that answered
    ring_talking = active_session is not None and active_session.state == "talking"
    if call["audio"] and talkback.panel == call["instance"] and not ring_talking:
        # in the background: this runs inside baresip's event handler, and stopping
        # FFmpeg can take up to 2 s - command answers from baresip must not wait for it
        spawn(talkback.stop(call["instance"]))


def on_baresip_disconnect(instance: str) -> None:
    """baresip of that panel restarted or hangs up the connection: its calls are gone,
    no CALL_CLOSED will come - end the panel sessions (and their talkback) now."""
    for call_id, call in list(panel_calls.items()):
        if call["instance"] == instance:
            spawn(_close_panel_call(call_id))


async def _limit_panel_call(instance: str, call_id: str, after: float, why: str) -> None:
    await asyncio.sleep(after)
    if call_id not in panel_calls:
        return
    logger.info("%s: %s - ending the session opened on the panel.", instance, why)
    client = baresip_clients.get(instance)
    try:
        if client is not None:
            await client.command("hangup", call_id)
    except Exception as e:
        logger.debug("%s: hangup of panel session failed: %s", instance, e)
    await _close_panel_call(call_id)       # also when baresip no longer answers


async def _panel_talkback(instance: str, call_id: str) -> None:
    await _talkback_start(instance)
    if call_id not in panel_calls:         # the panel hung up while the session was opening
        await talkback.stop(instance)


async def on_panel_call_event(instance: str, msg: dict) -> None:
    call_id, etype = msg.get("id"), msg.get("type")
    if not call_id:
        return
    if etype == "CALL_INCOMING":
        logger.info("%s: session opened on the panel.", instance)
        client = baresip_clients.get(instance)
        panel_calls[call_id] = {"instance": instance, "audio": False,
                                "gen": getattr(client, "generation", 0), "tasks": [
            spawn(_limit_panel_call(instance, call_id, PANEL_SESSION_MAX_SEC, "session limit reached"))]}
        spawn(stop_preview_grab())          # the panel's call opens the camera device now
    elif etype == "CALL_RTPESTAB" and msg.get("param") == "audio":
        call = panel_calls.get(call_id)
        # audio from the panel = somebody talks; a plain camera view sends none
        if call and not call["audio"] and active_session is None:
            call["audio"] = True
            logger.info("%s: the panel talks to the door.", instance)
            call["tasks"].append(spawn(_limit_panel_call(
                instance, call_id, _int_cfg("MAX_TALK_SEC", 180), "talk limit reached")))
            call["tasks"].append(spawn(_panel_talkback(instance, call_id)))
    elif etype == "CALL_CLOSED" and call_id in panel_calls:
        logger.info("%s: panel session ended (%s).", instance, msg.get("param"))
        await _close_panel_call(call_id)


# -------------------------------------------------------------------
# CSRF protection (dashboard forms)
# -------------------------------------------------------------------
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _host_port(netloc: str, scheme: str) -> tuple[str, int | None] | None:
    """(host, port) of 'host[:port]', lower case, default port dropped; None if malformed."""
    try:
        parts = urlsplit(f"//{netloc}")    # ValueError for a broken [IPv6] literal
        port = parts.port                  # ValueError for a port that is not 0-65535
    except ValueError:
        return None
    if not parts.hostname or "@" in parts.netloc:
        return None
    return parts.hostname, (None if port == _DEFAULT_PORTS[scheme] else port)


def _same_origin(origin: str, host: str) -> bool:
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    # an Origin header is exactly scheme://host[:port] - anything else ("null",
    # other schemes, paths, ...) is not the dashboard
    if (parts.scheme not in _DEFAULT_PORTS or parts.path not in ("", "/")
            or parts.query or parts.fragment):
        return False
    mine = _host_port(parts.netloc, parts.scheme)
    return mine is not None and mine == _host_port(host, parts.scheme)


async def require_same_origin(request: Request):
    """Refuse state-changing requests that a foreign web page made the browser send.

    Browsers always send Origin on a cross-site POST (and Sec-Fetch-Site on every
    request), so a request without Origin does not come from a foreign page: it is a
    non-browser client (curl, scripts, tests) and allowed. Host and Origin are compared
    as host[:port], case-insensitively; the scheme may differ (TLS-terminating proxy).
    """
    if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        logger.warning("CSRF check failed: cross-site request (origin=%r)", request.headers.get("origin"))
        raise HTTPException(status_code=403, detail="CSRF check failed: cross-site request")
    origin = request.headers.get("origin")
    if origin is not None:
        host = request.headers.get("host", "")
        if not _same_origin(origin, host):
            logger.warning("CSRF check failed: origin=%r host=%r", origin, host)
            raise HTTPException(status_code=403, detail="CSRF check failed: origin mismatch")


# -------------------------------------------------------------------
# DNS rebinding protection: a foreign web page can point its own domain name at this
# host, and then Origin and Host agree. Such a name is never a local one, so only
# local Host names are served.
# -------------------------------------------------------------------
LOCAL_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal")   # not registrable publicly
EXTRA_HOSTS = frozenset(h.strip().lower() for h in os.getenv("GIRA_ALLOWED_HOSTS", "").split(",")
                        if h.strip())


def _local_host(host: str) -> bool:
    """Host header names this machine in the local network: an IP address, a name
    without a dot, a local suffix or a name from GIRA_ALLOWED_HOSTS."""
    if not host:
        return True                        # browsers always send Host: not a web page
    parsed = _host_port(host, "http")
    if parsed is None:
        return False
    name = parsed[0]
    if "." not in name or name.endswith(LOCAL_SUFFIXES) or name in EXTRA_HOSTS:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


class LocalHostOnly:
    """Plain ASGI middleware (the live log stream passes through untouched)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            host = dict(scope["headers"]).get(b"host", b"").decode("latin-1")
            if not _local_host(host):
                logger.warning("Request refused: unknown host name %r", host)
                response = Response("Unknown host name - open the dashboard by IP address, or "
                                    "add the name to GIRA_ALLOWED_HOSTS.", status_code=421)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


# -------------------------------------------------------------------
# Lifespan
# -------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    for name, key, port in (("g1", "BARESIP_1_CTRL", 4444), ("g2", "BARESIP_2_CTRL", 4445)):
        host, p = _hostport(cached_config.get(key, ""), port)
        client = BaresipClient(name, host, p, on_event=on_baresip_event,
                               on_disconnect=on_baresip_disconnect)
        client.start()
        baresip_clients[name] = client
    await apply_protect_config()
    spawn(stream_watchdog())
    logger.info("Gira G1 bridge %s running.", VERSION)
    yield
    # never leave a panel ringing, or a session opened on a panel, without a supervisor
    if active_session is not None or panel_calls:
        logger.info("Shutting down during a call - hanging up.")
        await _hangup_all(list(baresip_clients.values()))
    for task in list(_bg_tasks):
        task.cancel()
    panel_calls.clear()                 # stopping the ctrl clients must not start cleanups
    await talkback.stop()
    await _shutdown_protect()
    for client in baresip_clients.values():
        await client.stop()
    baresip_clients.clear()


# -------------------------------------------------------------------
# UniFi Protect Integration API (ring events, RTSP URL, talkback)
# -------------------------------------------------------------------
def protect_ready() -> bool:
    return bool(cached_config.get("PROTECT_HOST") and cached_config.get("PROTECT_API_KEY"))


async def _shutdown_protect():
    global protect_client, ring_listener
    if ring_listener:
        await ring_listener.stop()
        ring_listener = None
    if protect_client:
        await protect_client.close()
        protect_client = None


_protect_lock = asyncio.Lock()


async def apply_protect_config():
    """(Re)create the API client and the ring-event listener after a config change.
    Serialised: two quick saves must not both create a listener (double ring events)."""
    async with _protect_lock:
        await _apply_protect_config()


async def _apply_protect_config():
    global protect_client, ring_listener, _protect_sig
    sig = (cached_config.get("PROTECT_HOST"), cached_config.get("PROTECT_API_KEY"),
           cached_config.get("PROTECT_CAMERA_ID"))
    if sig == _protect_sig and (protect_client or not protect_ready()):
        return
    _protect_sig = sig
    await _shutdown_protect()
    if not protect_ready():
        return
    protect_client = ProtectClient(cached_config["PROTECT_HOST"], cached_config["PROTECT_API_KEY"],
                                   scheme=PROTECT_SCHEME)
    if cached_config.get("PROTECT_CAMERA_ID"):
        ring_listener = RingListener(cached_config["PROTECT_HOST"],
                                     cached_config["PROTECT_API_KEY"],
                                     cached_config["PROTECT_CAMERA_ID"],
                                     on_ring=lambda item: request_ring("protect"),
                                     scheme="wss" if PROTECT_SCHEME == "https" else "ws")
        ring_listener.start()


def _gain_db() -> float:
    try:
        return float(cached_config.get("TALKBACK_GAIN_DB", "0"))
    except ValueError:
        return 0.0


async def _talkback_start(instance: str):
    if cached_config.get("TALKBACK_ENABLED") != "true":
        return
    # GIRA_TALKBACK_INPUT: FFmpeg input override, only for integration tests without ALSA
    test_input = os.getenv("GIRA_TALKBACK_INPUT", "").split() or None
    await talkback.start(instance, protect_client, cached_config.get("PROTECT_CAMERA_ID", ""),
                         _gain_db(), input_args=test_input)


app = FastAPI(title="UniFi to Gira G1 Bridge", version=VERSION, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(LocalHostOnly)


# -------------------------------------------------------------------
# Camera stream link: fetched from Protect and repaired automatically
# -------------------------------------------------------------------
_config_write_lock = threading.Lock()


def _env_line(key: str, value: str) -> str:
    return "{}='{}'".format(key, value.replace("\\", "\\\\").replace("'", "\\'"))


def _store_config(values: dict[str, str]) -> None:
    """Write all changed values in one go: a new file next to the old one, then an
    atomic rename. The media processes reading the config at a restart never see a
    half-written file, and two writers (dashboard, stream watchdog) cannot interleave.
    Comments and unknown lines stay as they are."""
    with _config_write_lock:
        directory = os.path.dirname(CONFIG_FILE) or "."
        os.makedirs(directory, exist_ok=True)
        try:
            with open(CONFIG_FILE) as f:
                lines = f.read().splitlines()
        except FileNotFoundError:
            lines = []
        written: set[str] = set()
        out = []
        for line in lines:
            stripped = line.strip()
            is_setting = "=" in stripped and not stripped.startswith("#")
            key = stripped.split("=", 1)[0].strip() if is_setting else ""
            if key in values:
                out.append(_env_line(key, values[key]))       # every copy of the key
                written.add(key)
            else:
                out.append(line)
        out += [_env_line(k, v) for k, v in values.items() if k not in written]
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".config.env.")   # mode 0600
        try:
            with os.fdopen(fd, "w") as f:
                f.write("\n".join(out) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, CONFIG_FILE)
        except BaseException:
            os.unlink(tmp)
            raise


async def refresh_stream_url() -> bool:
    """Ask Protect for the stream link; if it differs from the stored one
    (stream re-created, camera re-adopted, ...) store it and restart FFmpeg."""
    if not (protect_client and cached_config.get("PROTECT_CAMERA_ID")):
        return False
    try:
        url = await protect_client.get_rtsp_url(cached_config["PROTECT_CAMERA_ID"],
                                                cached_config["PROTECT_STREAM_QUALITY"])
    except ProtectError as e:
        logger.debug("Stream link check failed: %s", e)
        return False
    if url == cached_config.get("UNIFI_RTSP_URL"):
        return False
    logger.warning("Protect handed out a new camera stream link - restarting the camera stream.")
    await asyncio.to_thread(_store_config, {"UNIFI_RTSP_URL": url})
    await asyncio.to_thread(load_config_to_cache)
    await restart_when_idle(["ffmpeg_loopback"])   # a call may have started meanwhile
    return True


async def stream_watchdog():
    """While FFmpeg delivers no picture, check whether the stream link is still valid."""
    while True:
        await asyncio.sleep(STREAM_CHECK_INTERVAL)
        try:
            if not _fresh(FEED_FILE) and not call_in_progress():
                await refresh_stream_url()
        except Exception:
            logger.exception("stream watchdog failed")


# -------------------------------------------------------------------
# supervisord: status via XML-RPC on the unix socket, restart via supervisorctl
# -------------------------------------------------------------------
_SUPERVISOR_STATE_MAP = {
    "RUNNING": "active",
    "STARTING": "activating",
    "BACKOFF": "failed",
    "FATAL": "failed",
    "EXITED": "failed",
    "STOPPED": "inactive",
    "STOPPING": "inactive",
}


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str):
        super().__init__("localhost", timeout=3)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(3)
        self.sock.connect(self._path)


class _UnixTransport(xmlrpc.client.Transport):
    def __init__(self, path: str):
        super().__init__()
        self._path = path

    def make_connection(self, host):
        return _UnixHTTPConnection(self._path)


def _supervisor_states_sync() -> dict[str, str]:
    proxy = xmlrpc.client.ServerProxy("http://localhost", transport=_UnixTransport(SUPERVISOR_SOCK))
    return {p["name"]: _SUPERVISOR_STATE_MAP.get(p["statename"], "unknown")
            for p in proxy.supervisor.getAllProcessInfo()}


async def _supervisorctl(*args: str, timeout: float = 15.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "supervisorctl", "-c", SUPERVISOR_CONF, *args,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    return proc.returncode, out.decode("utf-8", "replace")


async def fetch_all_statuses() -> dict[str, str]:
    global _status_cache
    cache = _status_cache
    if cache and time.monotonic() - cache[0] < STATUS_CACHE_TTL:
        return cache[1]
    gen = _status_gen
    try:
        statuses = await asyncio.to_thread(_supervisor_states_sync)
    except Exception as e:
        logger.error("supervisor status failed: %s", e)
        return {}                            # not cached: ask again next time
    if gen == _status_gen:                   # no restart invalidated it meanwhile
        _status_cache = (time.monotonic(), statuses)
    return statuses


def _invalidate_status() -> None:
    global _status_cache, _status_gen
    _status_cache = None
    _status_gen += 1


def _compute_system_status(ffmpeg: str, g1: str, g2: str, panel2: bool = True) -> str:
    """Overall state; the baresip of panel 2 only counts when panel 2 is configured."""
    statuses = [ffmpeg, g1, g2] if panel2 else [ffmpeg, g1]
    if all(s == "active" for s in statuses):
        return "online"
    if all(s != "active" for s in statuses):
        return "offline"
    return "degraded"


async def get_system_status() -> str:
    s = await fetch_all_statuses()
    return _compute_system_status(s.get("ffmpeg_loopback", "unknown"),
                                  s.get("baresip_g1", "unknown"),
                                  s.get("baresip_g2", "unknown"), _panel2_configured())


def _panel2_configured() -> bool:
    return bool(cached_config.get("G1_PANEL_2_SIP"))


def call_in_progress() -> bool:
    return call_lock.locked() or panel_session() is not None


IDLE_POLL_SEC = 1.0
# the longest possible call: ring session at the highest dashboard limits, or a panel session
MAX_RESTART_WAIT = max(session_time_limit(120, 600), PANEL_SESSION_MAX_SEC)
_pending_restart: list[str] = []
_restart_waiting = False


async def restart_when_idle(services: list[str], max_wait: float = MAX_RESTART_WAIT) -> None:
    """Restart media processes only between calls - a restart ends a running call.
    Several saves during one call end in one restart afterwards; a save while that
    restart runs is picked up right after it."""
    global _restart_waiting
    _pending_restart.extend(s for s in services if s not in _pending_restart)
    if _restart_waiting:
        return                              # the running task takes these along
    _restart_waiting = True
    try:
        while _pending_restart:
            waited = 0.0
            if call_in_progress():
                logger.info("Settings saved during a call - restarting %s after it.",
                            " ".join(_pending_restart))
            while call_in_progress() and waited < max_wait:
                await asyncio.sleep(IDLE_POLL_SEC)
                waited += IDLE_POLL_SEC
            todo = list(_pending_restart)
            _pending_restart.clear()
            await async_restart_services(todo)
    finally:
        _restart_waiting = False


async def async_restart_services(services: list[str]):
    unknown = [s for s in services if s not in ALLOWED_SERVICES]
    if unknown:
        logger.error("Refusing to restart unknown services: %s", unknown)
        return
    _invalidate_status()
    if "bridge" in services:
        # Restarting ourselves: supervisor kills this process, and asyncio would
        # take the supervisorctl child down with it. Run it fully detached
        # (returns at once; fixed command, the service names are checked above).
        try:
            subprocess.Popen(  # noqa: ASYNC220, S603
                ["supervisorctl", "-c", SUPERVISOR_CONF, "restart", *services],  # noqa: S607
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            logger.error("Failed to restart services %s: %s", services, e)
        return
    try:
        code, out = await _supervisorctl("restart", *services, timeout=60.0)
        if code != 0:
            logger.error("Restart of %s returned %s: %s", services, code, out.strip())
    except Exception as e:
        logger.error("Failed to restart services %s: %s", services, e)
    _invalidate_status()


# -------------------------------------------------------------------
# Log files
# -------------------------------------------------------------------
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Z0-9]")


def strip_ansi(text: str) -> str:
    """baresip colours its errors with ANSI escapes - unreadable in the browser."""
    return _ANSI_RE.sub("", text)


def _read_tail(path: str, lines: int) -> str:
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - LOG_TAIL_BYTES))
        data = f.read().decode("utf-8", "replace")
    return "\n".join(data.splitlines()[-lines:])


def read_service_log(service_name: str, lines: int = 200,
                     after_cursor: str | None = None) -> tuple[str, str | None, bool]:
    """Return (text, cursor, reset). Cursor = '<inode>:<offset>'. reset = the text is
    not a continuation of the cursor (none given, or the file was rotated, emptied or
    is missing): it is the tail again and replaces what the page shows."""
    path = os.path.join(LOG_DIR, f"{service_name}.log")
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return ("" if after_cursor else "No logs available.", None, True)
    cursor = f"{st.st_ino}:{st.st_size}"
    reset = True
    try:
        if after_cursor:
            ino, _, off = after_cursor.partition(":")
            if ino == str(st.st_ino) and off.isdigit() and int(off) <= st.st_size:
                reset = False
                with open(path, "rb") as f:
                    f.seek(int(off))
                    data = f.read(LOG_TAIL_BYTES)
                if len(data) == LOG_TAIL_BYTES and b"\n" in data:
                    # more new log than one read: stop at a line end, the rest comes
                    # with the next poll instead of being skipped
                    data = data[:data.rindex(b"\n") + 1]
                cursor = f"{st.st_ino}:{int(off) + len(data)}"
                text = data.decode("utf-8", "replace").rstrip("\n")
                return strip_ansi(text), cursor, reset
        text = strip_ansi(_read_tail(path, lines))
        return (text or ("" if after_cursor else "No logs available.")), cursor, reset
    except OSError as e:
        return f"Error reading log: {e}", None, reset


async def _fetch_all_logs_and_status(cursors: dict[str, str] | None = None):
    """Returns (logs, status, cursors, reset). With cursors only what is new per log;
    a log listed in reset starts over (no or outdated cursor: rotated, emptied) and
    its text replaces what the page shows instead of being appended."""
    cur = cursors or {}
    pairs = list(zip(LOG_SERVICES, LOG_KEYS, strict=True))
    results = await asyncio.gather(
        *(asyncio.to_thread(read_service_log, s, after_cursor=cur.get(k)) for s, k in pairs)
    )
    statuses = await fetch_all_statuses()
    logs = {k: r[0] for k, r in zip(LOG_KEYS, results, strict=True)}
    new_cursors = {k: r[1] for k, r in zip(LOG_KEYS, results, strict=True) if r[1]}
    reset = [k for k, r in zip(LOG_KEYS, results, strict=True) if r[2]]
    status = {k: statuses.get(s, "unknown") for s, k in pairs}
    return logs, status, new_cursors, reset


def _parse_cursors(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    try:
        cur = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(cur, dict):
        return {}
    return {k: v for k, v in cur.items() if k in LOG_KEYS and isinstance(v, str)}


# -------------------------------------------------------------------
# Ringing
# -------------------------------------------------------------------
async def request_ring(source: str) -> str:
    """Entry for ring events.

    Pressed again while the panels still ring -> ring them anew (the G1 plays its
    ringtone only once per call). Pressed again during a conversation -> ignored.
    """
    global last_ring_time
    if call_lock.locked():
        session = active_session
        if session is not None and session.ring_again():
            return "ringing again"
        state = session.state if session is not None else "starting"
        why = {"talking": "conversation running", "closing": "the call is just ending"}
        logger.info("Ring from %s ignored (%s)", source, why.get(state, "the panels are ringing"))
        return "busy"
    now = time.monotonic()
    if now - last_ring_time < RING_MIN_INTERVAL:
        logger.info("Ring from %s ignored (second press within %ss)", source, RING_MIN_INTERVAL)
        return "duplicate"
    last_ring_time = now
    logger.info("Doorbell ring via %s", source)
    spawn(trigger_sip_calls())
    return "ringing"


async def trigger_sip_calls():
    global active_session, last_ring_result
    if call_lock.locked():
        logger.warning("Call sequence already active. Dropping duplicate.")
        return
    async with call_lock:
        panels = [
            Panel("g1", cached_config.get("G1_PANEL_1_SIP", ""), baresip_clients.get("g1")),
            Panel("g2", cached_config.get("G1_PANEL_2_SIP", ""), baresip_clients.get("g2")),
        ]
        panels = [p for p in panels if p.uri and p.client is not None]
        if not panels:
            logger.warning("No SIP targets configured. Skipping call.")
            return
        ring_timeout = _int_cfg("CALL_DURATION_SEC", 30)
        max_talk = _int_cfg("MAX_TALK_SEC", 180)
        # Camera stream down: ring anyway, as an audio call. (Baresip would wait
        # for a frame that never comes and could not end the call.)
        with_video = _fresh(FEED_FILE)
        if not with_video:
            logger.warning("No camera picture available - ringing without video.")
        session = RingSession(panels, ring_timeout, max_talk,
                              on_answered=_talkback_start, on_finished=talkback.stop,
                              with_video=with_video)
        peak = {"cpu": 0.0, "core_max": 0.0, "temp_c": 0.0, "fps_min": None}
        watcher = None
        try:
            # everything that can fail sits inside try: active_session must never stay set
            active_session = session
            await stop_preview_grab()
            watcher = spawn(_watch_load(peak))
            # safety net only: the session ends itself (ring timeout, re-rings, talk limit)
            result = await asyncio.wait_for(session.run(),
                                            timeout=session_time_limit(ring_timeout, max_talk))
            logger.info("Ring finished: outcome=%s answered_by=%s duration=%ss setup=%dms rings=%d",
                        result.outcome, result.answered_by, result.duration_sec, result.setup_ms,
                        result.rings)
            last_ring_result = {"outcome": result.outcome, "answered_by": result.answered_by,
                                "duration_sec": result.duration_sec, "rings": result.rings,
                                "setup_ms": result.setup_ms, "video": with_video,
                                "time": time.strftime("%Y-%m-%d %H:%M:%S")}
            stuck = result.unresponsive
        except Exception as e:             # incl. TimeoutError of the overall limit
            if isinstance(e, TimeoutError):
                logger.error("Ring sequence timed out — forcing hangup.")
            else:
                logger.exception("Ring sequence failed — forcing hangup.")
            stuck = await _hangup_all([p.client for p in panels])
            await talkback.stop()          # the cancelled session could not stop it any more
            last_ring_result = {"outcome": "error", "answered_by": None, "duration_sec": 0,
                                "rings": getattr(session, "rings", 1), "setup_ms": 0, "video": with_video,
                                "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        finally:
            active_session = None
            if watcher is not None:
                watcher.cancel()
        last_ring_result["peak"] = peak
    if stuck:
        # connected but not answering = hanging baresip -> only a restart helps
        logger.error("Baresip %s does not respond - restarting it.", ", ".join(stuck))
        await async_restart_services([f"baresip_{name}" for name in stuck])


async def _watch_load(peak: dict) -> None:
    """Record the highest load of the Pi while a call runs (the only busy phase)."""
    while True:
        s = await asyncio.to_thread(sysstats.sample) or {}
        for key in ("cpu", "core_max", "temp_c"):
            peak[key] = max(peak[key], s.get(key) or 0.0)
        feed = read_feed_stats()
        if feed:
            peak["fps_min"] = min(feed["fps"], peak["fps_min"] if peak["fps_min"] is not None
                                  else feed["fps"])
        await asyncio.sleep(2)


async def _hangup_all(clients: list[BaresipClient]) -> list[str]:
    """Hang up everywhere; returns the instances whose baresip did not answer."""
    stuck = []
    for c in clients:
        if not c.connected:
            continue
        try:
            await c.command("hangupall")
        except TimeoutError:
            stuck.append(c.name)
        except Exception as e:
            logger.debug("hangupall on %s failed: %s", c.name, e)
    return stuck


# -------------------------------------------------------------------
# Routes
# -------------------------------------------------------------------
@app.get("/health")
async def health():
    """Container health: the web app runs and controls the baresip of panel 1."""
    g1 = baresip_clients.get("g1")
    sip = bool(g1 and g1.connected)
    events = bool(ring_listener and ring_listener.connected)
    body = {"status": "ok" if sip else "sip control down", "sip": sip, "ring_events": events}
    return JSONResponse(body, status_code=200 if sip else 503)


def _call_state() -> dict:
    s = active_session
    if s is not None:
        return {"state": s.state, "answered_by": s.answered_by}
    p = panel_session()
    if p is not None:                      # camera view / call started on a panel
        return {"state": "panel", "answered_by": p["instance"], "audio": p["audio"]}
    return {"state": "idle", "answered_by": None}


@app.get("/api/status")
async def api_status():
    s = await fetch_all_statuses()
    ffmpeg = s.get("ffmpeg_loopback", "unknown")
    g1 = s.get("baresip_g1", "unknown")
    g2 = s.get("baresip_g2", "unknown")
    return {
        "ffmpeg": ffmpeg,
        "baresip_g1": g1,
        "baresip_g2": g2,
        "ctrl_g1": bool(baresip_clients.get("g1") and baresip_clients["g1"].connected),
        "ctrl_g2": bool(baresip_clients.get("g2") and baresip_clients["g2"].connected),
        "call": _call_state(),
        "last_ring": last_ring_result,
        "preview": _fresh(FEED_FILE),
        "feed": read_feed_stats(),
        "pi": await asyncio.to_thread(sysstats.sample),
        "protect": {
            "configured": protect_ready(),
            "camera": bool(cached_config.get("PROTECT_CAMERA_ID")),
            "events": ("off" if not ring_listener else
                       "connected" if ring_listener.connected else "connecting"),
            "events_error": ring_listener.last_error if ring_listener else "",
        },
        "talkback": {"enabled": cached_config.get("TALKBACK_ENABLED") == "true",
                     "state": talkback.state, "error": talkback.last_error,
                     "panel": talkback.panel},
        "panel2_configured": _panel2_configured(),
        "system": _compute_system_status(ffmpeg, g1, g2, _panel2_configured()),
    }


def _camera_busy() -> bool:
    """A call uses the camera device (or is about to open it)."""
    return call_lock.locked() or active_session is not None or panel_session() is not None


_preview_cache: dict = {"t": 0.0, "data": None}
_preview_lock = asyncio.Lock()
_preview_proc: asyncio.subprocess.Process | None = None


async def stop_preview_grab() -> None:
    """End a running preview grab at once: while it reads /dev/video98, baresip
    could get 'device busy' when it opens the camera for a call."""
    proc = _preview_proc
    if proc is not None and proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):   # ended by itself in the meantime
            proc.kill()
        await proc.wait()


def _preview_cmd() -> list[str]:
    custom = os.getenv("GIRA_PREVIEW_CMD")          # tests only
    if custom:
        return shlex.split(custom)
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "v4l2", "-i", PREVIEW_DEVICE, "-frames:v", "1",
            "-q:v", "7", "-f", "mjpeg", "pipe:1"]


async def grab_preview() -> bytes | None:
    """One frame from the virtual camera, i.e. exactly what panel 1 receives.

    Grabbed on demand (only while a dashboard is open) instead of being a side
    output of the streaming FFmpeg: a 0.5 fps output there made FFmpeg 7 release
    the panel video in 2-second bursts. Not grabbed during a call, so nothing
    else touches the camera device while Baresip streams from it.
    """
    global _preview_proc
    if _camera_busy():
        return None       # no grab during a call - and no old frame passed off as live
    cached = _preview_cache["data"]
    if cached and time.monotonic() - _preview_cache["t"] < PREVIEW_MAX_AGE:
        return cached
    async with _preview_lock:
        cached = _preview_cache["data"]
        if _camera_busy():                 # a call may have started while we waited
            return None
        if cached and time.monotonic() - _preview_cache["t"] < PREVIEW_MAX_AGE:
            return cached
        try:
            proc = await asyncio.create_subprocess_exec(
                *_preview_cmd(), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            logger.debug("Preview grab failed to start: %s", e)
            return None
        _preview_proc = proc
        try:
            if _camera_busy():             # a call started while FFmpeg was launched
                await stop_preview_grab()
                return None
            out, err = await asyncio.wait_for(proc.communicate(), timeout=4)
        except TimeoutError:
            await stop_preview_grab()
            logger.debug("Preview grab timed out")
            return None
        finally:
            _preview_proc = None
        if proc.returncode != 0 or not out.startswith(b"\xff\xd8"):
            logger.debug("Preview grab failed: %s", err.decode(errors="replace").strip()[-300:])
            return None
        _preview_cache.update(t=time.monotonic(), data=out)
        return out


@app.get("/api/preview.jpg")
async def preview():
    """Current frame exactly as it is sent to the Gira G1."""
    if not _fresh(FEED_FILE):          # FFmpeg not delivering -> no "live" picture
        raise HTTPException(status_code=404, detail="No current preview")
    data = await grab_preview()
    if not data:
        raise HTTPException(status_code=404, detail="No current preview")
    return Response(content=data, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, msg: str | None = None):
    return templates.TemplateResponse(request, "index.html", {
        "config": cached_config,
        "message": msg,
        "system_status": await get_system_status(),
        "last_ring": last_ring_result,
        "fps_choices": VIDEO_FPS_CHOICES,
        "stream_qualities": STREAM_QUALITIES,
        "video_profiles": VIDEO_PROFILES,
        "panel2_configured": _panel2_configured(),
    })


@app.get("/logs", response_class=HTMLResponse)
async def system_logs(request: Request):
    logs, status, cursors, _ = await _fetch_all_logs_and_status()
    return templates.TemplateResponse(request, "logs.html",
                                      {"logs": logs, "status": status, "cursors": cursors})


@app.get("/api/logs")
async def api_logs(cursors: str | None = Query(None)):
    logs, status, new_cursors, reset = await _fetch_all_logs_and_status(_parse_cursors(cursors))
    return {"logs": logs, "status": status, "cursors": new_cursors, "reset": reset}


@app.get("/api/logs/stream")
async def logs_stream(request: Request, cursors: str | None = Query(None)):
    """Live logs. Every message carries the cursors; a page that reconnects (tab back
    in front, network blip) passes them and continues seamlessly instead of reloading.

    Message: {"status", "cursors", "full": bool, "reset": [keys], "logs"?: {key: text}}
    full = every log is replaced; otherwise logs in reset are replaced, the rest appended."""
    start = _parse_cursors(cursors)

    async def event_generator():
        cur = dict(start)
        first = True
        while first or not await request.is_disconnected():
            if not first:
                await asyncio.sleep(SSE_POLL_INTERVAL)
            logs, status, new_cursors, reset = await _fetch_all_logs_and_status(cur or None)
            cur.update(new_cursors)
            full = first and not start
            payload = {"status": status, "cursors": cur, "full": full,
                       "reset": [] if full else reset}
            if full or any(logs.values()) or reset:
                payload["logs"] = logs
            first = False
            yield f"data: {json.dumps(payload)}\n\n"
    return StreamingResponse(event_generator(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


HOST_RE = re.compile(r"^([A-Za-z0-9.\-]{1,253}|\[[0-9a-fA-F:]+\])(?::(\d{1,5}))?$")
# sip:user@host[:port][;param=value...] - no whitespace, quotes or angle brackets
SIP_RE = re.compile(r"^sip:[A-Za-z0-9._~%!$&*+=\-]+@([A-Za-z0-9.\-]{1,253}|\[[0-9a-fA-F:]+\])"
                    r"(?::(\d{1,5}))?(;[A-Za-z0-9._\-]+(=[A-Za-z0-9._\-]+)?)*$")


def valid_host(value: str) -> bool:
    """Console address: host name or IP, optional port 1-65535."""
    m = HOST_RE.match(value)
    return bool(m) and (m.group(2) is None or 1 <= int(m.group(2)) <= 65535)


class ConfigUpdate(BaseModel):
    PROTECT_HOST: str
    PROTECT_API_KEY: str
    PROTECT_CAMERA_ID: str
    PROTECT_STREAM_QUALITY: str = "medium"
    G1_PANEL_1_SIP: str
    G1_PANEL_2_SIP: str
    CALL_DURATION_SEC: int = Field(ge=5, le=120)
    MAX_TALK_SEC: int = Field(ge=30, le=600)
    VIDEO_LAYOUT: str
    VIDEO_CROP_TOP: float = Field(ge=0.0, le=0.5)
    VIDEO_FPS: int
    VIDEO_PROFILE: str = "vga"
    TALKBACK_GAIN_DB: float = Field(ge=-12.0, le=15.0)

    @field_validator("PROTECT_HOST")
    @classmethod
    def validate_host(cls, v):
        v = v.strip()
        if not valid_host(v):
            raise ValueError("Console address: IP or hostname without http:// (port 1-65535)")
        return v

    @field_validator("PROTECT_API_KEY")
    @classmethod
    def validate_key(cls, v):
        v = v.strip()
        if not re.fullmatch(r"[A-Za-z0-9_\-.]{8,200}", v):
            raise ValueError("API key missing or contains invalid characters")
        return v

    @field_validator("PROTECT_CAMERA_ID")
    @classmethod
    def validate_camera(cls, v):
        v = v.strip()
        if not re.fullmatch(r"[A-Za-z0-9]{6,64}", v):
            raise ValueError("Pick the doorbell camera (button Load)")
        return v

    @field_validator("PROTECT_STREAM_QUALITY", "VIDEO_PROFILE", "VIDEO_LAYOUT", "VIDEO_FPS")
    @classmethod
    def validate_choice(cls, v, info):
        allowed = {"PROTECT_STREAM_QUALITY": STREAM_QUALITIES, "VIDEO_PROFILE": tuple(VIDEO_PROFILES),
                   "VIDEO_LAYOUT": VIDEO_LAYOUTS, "VIDEO_FPS": VIDEO_FPS_CHOICES}[info.field_name]
        if v not in allowed:
            raise ValueError(f"must be one of {allowed}")
        return v

    @field_validator("G1_PANEL_1_SIP", "G1_PANEL_2_SIP")
    @classmethod
    def validate_sip(cls, v, info):
        v = v.strip()
        if not v and info.field_name == "G1_PANEL_2_SIP":
            return v                                   # second panel is optional
        m = SIP_RE.match(v)
        if not m or (m.group(2) is not None and not 1 <= int(m.group(2)) <= 65535):
            raise ValueError("Must be a valid SIP URI (e.g. sip:name@192.168.1.100)")
        return v


def _number(raw: str) -> str:
    """Form number as typed (decimal comma allowed). Invalid input is not replaced by a
    default here - the model rejects it, so a typo never saves a value nobody chose."""
    return (raw or "").strip().replace(",", ".")


def _redirect(msg: str) -> RedirectResponse:
    return RedirectResponse(url=f"/?msg={quote(msg, safe='')}", status_code=303)


@app.post("/update-config", dependencies=[Depends(require_same_origin)])
async def update_config(
    PROTECT_HOST: str = Form(""),
    PROTECT_API_KEY: str = Form(""),
    PROTECT_CAMERA_ID: str = Form(""),
    PROTECT_STREAM_QUALITY: str = Form("medium"),
    G1_PANEL_1_SIP: str = Form(""),
    G1_PANEL_2_SIP: str = Form(""),
    CALL_DURATION_SEC: str = Form("30"),
    MAX_TALK_SEC: str = Form("180"),
    VIDEO_LAYOUT: str = Form("portrait_face"),
    VIDEO_CROP_TOP: str = Form("0.15"),
    VIDEO_FPS: str = Form("15"),
    VIDEO_PROFILE: str = Form("vga"),
    TALKBACK_GAIN_DB: str = Form("0"),
    TALKBACK_ENABLED: str | None = Form(None),
    DEBUG_LOGGING: str | None = Form(None),
):
    try:
        validated = ConfigUpdate(
            PROTECT_HOST=PROTECT_HOST,
            # empty field = keep the saved key (never sent to the browser), but only
            # for the same console - a new address must not receive the saved key
            PROTECT_API_KEY=PROTECT_API_KEY or _stored_key_for(PROTECT_HOST.strip()),
            PROTECT_CAMERA_ID=PROTECT_CAMERA_ID,
            PROTECT_STREAM_QUALITY=PROTECT_STREAM_QUALITY,
            G1_PANEL_1_SIP=G1_PANEL_1_SIP,
            G1_PANEL_2_SIP=G1_PANEL_2_SIP,
            CALL_DURATION_SEC=_number(CALL_DURATION_SEC),
            MAX_TALK_SEC=_number(MAX_TALK_SEC),
            VIDEO_LAYOUT=VIDEO_LAYOUT,
            VIDEO_CROP_TOP=_number(VIDEO_CROP_TOP),
            VIDEO_FPS=_number(VIDEO_FPS),
            VIDEO_PROFILE=VIDEO_PROFILE,
            TALKBACK_GAIN_DB=_number(TALKBACK_GAIN_DB),
        )
    except Exception as e:
        err_msg = str(e).split("\n")[0][:80]
        if hasattr(e, "errors"):
            with contextlib.suppress(Exception):    # keep the plain message then
                first = e.errors()[0]
                err_msg = f"{first['loc'][0]}: {first['msg']}"[:100]
        return _redirect(f"Validation Failed: {err_msg}")

    old = dict(cached_config)
    values = {
        "PROTECT_HOST": validated.PROTECT_HOST,
        "PROTECT_API_KEY": validated.PROTECT_API_KEY,
        "PROTECT_CAMERA_ID": validated.PROTECT_CAMERA_ID,
        "PROTECT_STREAM_QUALITY": validated.PROTECT_STREAM_QUALITY,
        "UNIFI_RTSP_URL": old.get("UNIFI_RTSP_URL", ""),
        "G1_PANEL_1_SIP": validated.G1_PANEL_1_SIP,
        "G1_PANEL_2_SIP": validated.G1_PANEL_2_SIP,
        "CALL_DURATION_SEC": str(validated.CALL_DURATION_SEC),
        "MAX_TALK_SEC": str(validated.MAX_TALK_SEC),
        "VIDEO_LAYOUT": validated.VIDEO_LAYOUT,
        "VIDEO_CROP_TOP": f"{validated.VIDEO_CROP_TOP:.2f}",
        "VIDEO_FPS": str(validated.VIDEO_FPS),
        "VIDEO_PROFILE": validated.VIDEO_PROFILE,
        "TALKBACK_GAIN_DB": f"{validated.TALKBACK_GAIN_DB:g}",
        "TALKBACK_ENABLED": "true" if TALKBACK_ENABLED else "false",
        "DEBUG_LOGGING": "true" if DEBUG_LOGGING else "false",
    }

    # The camera stream link comes from Protect. Ask again whenever the source
    # changed or no link is stored yet (first save).
    note = ""
    source_keys = ("PROTECT_HOST", "PROTECT_API_KEY", "PROTECT_CAMERA_ID", "PROTECT_STREAM_QUALITY")
    if not values["UNIFI_RTSP_URL"] or any(old.get(k, "") != values[k] for k in source_keys):
        client = ProtectClient(validated.PROTECT_HOST, validated.PROTECT_API_KEY, scheme=PROTECT_SCHEME)
        try:
            values["UNIFI_RTSP_URL"] = await client.get_rtsp_url(validated.PROTECT_CAMERA_ID,
                                                                 validated.PROTECT_STREAM_QUALITY)
            note = f" · {validated.PROTECT_STREAM_QUALITY} quality stream fetched from Protect"
        except ProtectError as e:
            return _redirect(f"Validation Failed: {e}")
        finally:
            await client.close()

    changed = {k: v for k, v in values.items() if old.get(k, "") != v}
    await asyncio.to_thread(_store_config, changed)
    await asyncio.to_thread(load_config_to_cache)
    await apply_protect_config()

    # restart only the processes whose input changed (every restart = no calls for ~3 s)
    restart = []
    if {"UNIFI_RTSP_URL", "VIDEO_LAYOUT", "VIDEO_CROP_TOP", "VIDEO_FPS", "VIDEO_PROFILE",
            "DEBUG_LOGGING"} & set(changed):
        restart.append("ffmpeg_loopback")
    if {"VIDEO_FPS", "VIDEO_PROFILE", "TALKBACK_ENABLED",
            "DEBUG_LOGGING"} & set(changed):
        restart += ["baresip_g1", "baresip_g2"]
    if restart:
        busy = call_in_progress()
        spawn(restart_when_idle(restart))
        msg = ("Settings saved - applied after the running call" if busy
               else "Settings saved - restarting " + " ".join(restart))
    elif changed:
        msg = "Settings saved"
    else:
        msg = "No changes"
    return _redirect(msg + note)


def _stored_key_for(host: str) -> str:
    """The saved API key - but only for the console it was saved for. An address typed
    into the form must never receive it: it could be a server the typist controls."""
    if host and host.lower() == cached_config.get("PROTECT_HOST", "").lower():
        return cached_config.get("PROTECT_API_KEY", "")
    return ""


@app.post("/api/protect/cameras", dependencies=[Depends(require_same_origin)])
async def protect_cameras(host: str = Form(""), api_key: str = Form("")):
    """Camera list for the dashboard picker. Empty key = the saved key (same console only)."""
    host = host.strip() or cached_config.get("PROTECT_HOST", "")
    api_key = api_key.strip() or _stored_key_for(host)
    if not host:
        raise HTTPException(status_code=400, detail="Console address required")
    if not api_key:
        raise HTTPException(status_code=400, detail="Enter the API key"
                            + (" for this console address" if cached_config.get("PROTECT_API_KEY")
                               else ""))
    if not valid_host(host):
        raise HTTPException(status_code=400, detail="Invalid console address")
    client = ProtectClient(host, api_key, scheme=PROTECT_SCHEME)
    try:
        cams = await client.list_cameras()
    except ProtectError as e:
        logger.warning("Camera list failed: %s", e)
        raise HTTPException(status_code=502, detail=str(e)) from e
    except Exception as e:  # never answer with a bare 500 page
        logger.exception("Camera list failed unexpectedly")
        raise HTTPException(status_code=502, detail=f"{type(e).__name__}: {e}") from e
    finally:
        await client.close()
    cams.sort(key=lambda c: (not c["hasSpeaker"], c["name"].lower()))
    return {"cameras": cams}


@app.post("/test-talkback", dependencies=[Depends(require_same_origin)])
async def test_talkback():
    if call_in_progress():
        return _redirect("A call is running")
    if not (protect_client and cached_config.get("PROTECT_CAMERA_ID")):
        return _redirect("Validation Failed: set up the Protect API and camera first")
    ok = await talkback.test_tone(protect_client, cached_config["PROTECT_CAMERA_ID"], _gain_db())
    if ok:
        return _redirect("Test tone sent to the door speaker")
    return _redirect(f"Validation Failed: talkback - {talkback.last_error}")


@app.post("/test-ring", dependencies=[Depends(require_same_origin)])
async def test_ring():
    if call_in_progress():
        return _redirect("A call is already running")
    spawn(trigger_sip_calls())
    return _redirect("Test ring started")


@app.post("/hangup", dependencies=[Depends(require_same_origin)])
async def hangup():
    """Abort a running ring/call (e.g. after a test ring)."""
    stuck = await _hangup_all(list(baresip_clients.values()))
    if stuck:
        spawn(async_restart_services([f"baresip_{name}" for name in stuck]))
        return _redirect(f"Validation Failed: baresip {' '.join(stuck)} did not answer - restarting it")
    return _redirect("Hung up")


@app.post("/restart-system", dependencies=[Depends(require_same_origin)])
async def restart_system(background_tasks: BackgroundTasks):
    background_tasks.add_task(async_restart_services,
                              ["ffmpeg_loopback", "baresip_g1", "baresip_g2", "bridge"])
    return _redirect("Services restarting")
