"""
Client for the official UniFi Protect Integration API (local console, API key).

Endpoints used (Protect API v7.4.114):
  GET  /v1/cameras                         camera list (featureFlags.hasSpeaker)
  GET  /v1/cameras/{id}/rtsps-stream       existing RTSPS stream URLs
  POST /v1/cameras/{id}/rtsps-stream       create stream qualities
  POST /v1/cameras/{id}/talkback-session   {url, codec, samplingRate, bitsPerSample}, 409 = busy
  WS   /v1/subscribe/events                {"type":"add","item":{"type":"ring","device":<cameraId>,...}}

The console uses a self-signed certificate -> TLS verification is disabled
(LAN only). Proxies from the environment are ignored on purpose.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import httpx
from websockets.asyncio.client import connect as ws_connect

logger = logging.getLogger("gira-bridge.protect")

API_PREFIX = "/proxy/protect/integration"
RECONNECT_MIN_SEC = 2.0
RECONNECT_MAX_SEC = 30.0


class ProtectError(Exception):
    pass


class TalkbackBusy(ProtectError):
    """HTTP 409: another talkback session is already running on the camera."""


@dataclass
class TalkbackSession:
    url: str
    codec: str
    sampling_rate: int
    bits_per_sample: int = 16


def normalize_rtsp_url(url: str) -> str:
    """Protect hands out rtsps://<host>:7441/<alias>?enableSrtp. FFmpeg cannot
    decrypt SRTP, so use the plain RTSP variant rtsp://<host>:7447/<alias>."""
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme == "rtsps" and (parts.port in (None, 7441)):
        netloc = f"{parts.hostname}:7447"
        if parts.username:
            netloc = f"{parts.username}:{parts.password or ''}@{netloc}"
        return urlunsplit(("rtsp", netloc, parts.path, "", ""))
    return url


def _insecure_ssl() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class ProtectClient:
    def __init__(self, host: str, api_key: str, scheme: str = "https",
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 5.0):
        self.host = host.strip()
        self.api_key = api_key.strip()
        self.scheme = scheme
        self.base = f"{scheme}://{self.host}{API_PREFIX}"
        self._http = httpx.AsyncClient(
            base_url=self.base, verify=False, trust_env=False, timeout=timeout,
            headers={"X-API-Key": self.api_key, "Accept": "application/json"},
            transport=transport,
        )

    @property
    def configured(self) -> bool:
        return bool(self.host and self.api_key)

    async def close(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            resp = await self._http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise ProtectError(f"Protect not reachable at {self.host}: {e}") from e
        if resp.status_code == 401:
            raise ProtectError("Protect rejected the API key (401)")
        return resp

    @staticmethod
    def _json(resp: httpx.Response, what: str):
        try:
            return resp.json()
        except ValueError:
            ctype = resp.headers.get("content-type", "?").split(";")[0]
            raise ProtectError(
                f"{what}: answer is not JSON (HTTP {resp.status_code}, {ctype}) - is this the "
                "UniFi console running Protect, and is the key a local 'Integrations' API key?"
            ) from None

    async def list_cameras(self) -> list[dict]:
        resp = await self._request("GET", "/v1/cameras")
        if resp.status_code == 403:
            raise ProtectError("Protect denied access (403) - API key lacks Protect permission")
        if resp.status_code != 200:
            raise ProtectError(f"GET /v1/cameras -> HTTP {resp.status_code}")
        data = self._json(resp, "camera list")
        if not isinstance(data, list):
            raise ProtectError("camera list: unexpected answer format")
        cams = []
        for c in data:
            if not isinstance(c, dict):
                continue
            ff = c.get("featureFlags") or {}
            cams.append({"id": c.get("id"), "name": c.get("name") or c.get("id"),
                         "state": c.get("state"), "hasSpeaker": bool(ff.get("hasSpeaker")),
                         "hasMic": bool(ff.get("hasMic")),
                         "hasPackageCamera": bool(c.get("hasPackageCamera"))})
        return cams

    async def get_rtsp_url(self, camera_id: str, quality: str = "low") -> str:
        """Return the RTSP URL for one quality, creating the stream if needed."""
        path = f"/v1/cameras/{camera_id}/rtsps-stream"
        resp = await self._request("GET", path)
        url = None
        if resp.status_code == 200:
            data = self._json(resp, "rtsps-stream")
            url = data.get(quality) if isinstance(data, dict) else None
        if not url:
            resp = await self._request("POST", path, json={"qualities": [quality]})
            if resp.status_code != 200:
                raise ProtectError(f"POST rtsps-stream -> HTTP {resp.status_code}")
            data = self._json(resp, "rtsps-stream")
            url = data.get(quality) if isinstance(data, dict) else None
        if not url:
            raise ProtectError(f"Protect returned no '{quality}' stream")
        return normalize_rtsp_url(url)

    async def create_talkback(self, camera_id: str) -> TalkbackSession:
        resp = await self._request("POST", f"/v1/cameras/{camera_id}/talkback-session")
        if resp.status_code == 409:
            raise TalkbackBusy("another talkback session is running on the camera")
        if resp.status_code != 200:
            raise ProtectError(f"talkback-session -> HTTP {resp.status_code}: {resp.text[:200]}")
        d = self._json(resp, "talkback-session")
        if not isinstance(d, dict):
            raise ProtectError("talkback-session: unexpected answer format")
        return TalkbackSession(url=str(d.get("url", "")), codec=str(d.get("codec", "")).lower(),
                               sampling_rate=int(d.get("samplingRate") or 0),
                               bits_per_sample=int(d.get("bitsPerSample") or 16))


RingCallback = Callable[[dict], Awaitable[None]]


class RingListener:
    """Keeps the /v1/subscribe/events WebSocket open and reports ring events
    of one camera (or of all cameras if camera_id is empty)."""

    def __init__(self, host: str, api_key: str, camera_id: str, on_ring: RingCallback,
                 scheme: str = "wss") -> None:
        self.url = f"{scheme}://{host}{API_PREFIX}/v1/subscribe/events"
        self.api_key = api_key
        self.camera_id = camera_id
        self.on_ring = on_ring
        self.scheme = scheme
        self.connected = False
        self.last_error = ""
        self._seen: deque[str] = deque(maxlen=50)
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="protect-ring-listener")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self.connected = False

    def is_ring(self, msg: dict) -> bool:
        if msg.get("type") != "add":
            return False                 # "update" = end of an event, not a new ring
        item = msg.get("item") or {}
        if item.get("type") != "ring":
            return False
        if self.camera_id and item.get("device") != self.camera_id:
            return False
        event_id = str(item.get("id") or "")
        if event_id:
            if event_id in self._seen:
                return False
            self._seen.append(event_id)
        return True

    async def _run(self) -> None:
        delay = RECONNECT_MIN_SEC
        ssl_ctx = _insecure_ssl() if self.scheme == "wss" else None
        while True:
            try:
                async with ws_connect(self.url, additional_headers={"X-API-Key": self.api_key},
                                      ssl=ssl_ctx, proxy=None, open_timeout=10,
                                      ping_interval=20, ping_timeout=20) as ws:
                    self.connected = True
                    self.last_error = ""
                    delay = RECONNECT_MIN_SEC
                    logger.info("Protect event stream connected (ring events live).")
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if isinstance(msg, dict) and self.is_ring(msg):
                            logger.info("Ring event from Protect (camera %s).",
                                        msg["item"].get("device"))
                            try:
                                await self.on_ring(msg["item"])
                            except Exception:
                                logger.exception("ring callback failed")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = re.sub(r"\s+", " ", str(e))[:160] or type(e).__name__
                if self.connected:
                    logger.warning("Protect event stream lost: %s", self.last_error)
                else:
                    logger.debug("Protect event stream connect failed: %s", self.last_error)
            self.connected = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_SEC)
