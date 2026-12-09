"""
Two-way audio: Gira G1 microphone -> UniFi G6 Entry speaker.

  baresip (panel gN) --PCMU 8 kHz--> ALSA loopback plughw:Loopback,0,N
  FFmpeg  <-- plughw:Loopback,1,N --> encode as Protect requests (Opus/AAC)
          --RTP/UDP--> talkback session URL from the Protect API

Started when a panel answers, stopped when the call ends.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time

from protect_api import ProtectClient, ProtectError, TalkbackBusy, TalkbackSession

logger = logging.getLogger("gira-bridge.talkback")

PANEL_SUBSTREAM = {"g1": 1, "g2": 2}       # ALSA loopback substream per baresip instance
OPUS_RATES = (8000, 12000, 16000, 24000, 48000)
URL_RE = re.compile(r"^(rtp|udp)://[A-Za-z0-9.\-\[\]:]+:\d{1,5}/?$")
BUSY_RETRIES = 3


# FFmpeg notes that say nothing about a problem (the loopback input has no channel
# layout tag; FFmpeg correctly assumes mono).
HARMLESS_FFMPEG_LINES = ("Guessed Channel Layout", "Last message repeated")
MAX_LOGGED_WARNINGS = 10      # per talkback session - keeps a noisy call from flooding the log


def alsa_capture_device(instance: str) -> str:
    return f"plughw:Loopback,1,{PANEL_SUBSTREAM[instance]}"


def build_output_args(session: TalkbackSession, gain_db: float) -> list[str]:
    """FFmpeg encoder/muxer arguments for the format Protect asked for."""
    if not URL_RE.match(session.url):
        raise ProtectError(f"unexpected talkback URL {session.url!r}")
    codec = session.codec
    rate = session.sampling_rate or 24000
    # Float processing: a loud G1 microphone would otherwise clip inside the
    # high-pass filter (16-bit) and sound distorted at the door. The limiter keeps
    # peaks 1 dB below full scale, also after a volume boost.
    filters = ["aformat=sample_fmts=flt", "highpass=f=120"]
    if gain_db:
        filters.append(f"volume={gain_db:+.1f}dB")
    filters.append("alimiter=limit=0.89:level=false")
    common = ["-af", ",".join(filters), "-ac", "1"]
    if codec == "opus":
        if rate not in OPUS_RATES:          # e.g. 22050 -> nearest valid Opus rate
            rate = min(OPUS_RATES, key=lambda r: abs(r - rate))
        return [*common, "-ar", str(rate), "-c:a", "libopus", "-application", "voip",
                "-b:a", "32k", "-frame_duration", "20", "-f", "rtp", session.url]
    if codec == "aac":
        return [*common, "-ar", str(rate), "-c:a", "aac", "-b:a", "48k",
                "-f", "adts", session.url]
    raise ProtectError(f"talkback codec '{codec}' not supported")


class Talkback:
    def __init__(self) -> None:
        self.state = "idle"            # idle | starting | active | error | off
        self.last_error = ""
        self.panel: str | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._log_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._gen = 0                  # +1 on every start/stop: a stale start gives up

    async def _create_session(self, client: ProtectClient, camera_id: str) -> TalkbackSession:
        for attempt in range(BUSY_RETRIES):
            try:
                return await client.create_talkback(camera_id)
            except TalkbackBusy:
                if attempt == BUSY_RETRIES - 1:
                    raise
                logger.info("Talkback busy on camera, retrying in 1 s")
                await asyncio.sleep(1.0)
        raise TalkbackBusy("busy")

    async def start(self, instance: str, client: ProtectClient | None, camera_id: str,
                    gain_db: float = 0.0, input_args: list[str] | None = None) -> bool:
        """Open a talkback session and start streaming. input_args overrides the
        ALSA input (tests / test tone).

        The Protect request (up to ~17 s when the camera is busy or slow) runs without
        holding the lock, so hanging up never waits for it: a stop() in the meantime
        bumps the generation and this start then gives up instead of streaming."""
        async with self._lock:
            await self._stop_locked()
            if client is None or not client.configured or not camera_id:
                self.state = "off"
                return False
            self._gen += 1
            gen = self._gen
            self.state, self.panel = "starting", instance
        t0 = time.monotonic()
        try:
            session = await self._create_session(client, camera_id)
            out = build_output_args(session, gain_db)
        except ProtectError as e:
            if gen == self._gen:
                self.state, self.last_error, self.panel = "error", str(e), None
            logger.error("Talkback not started: %s", e)
            return False
        except asyncio.CancelledError:
            if gen == self._gen:               # the call ended while Protect was asked
                self.state, self.panel = "idle", None
            raise
        inp = input_args or ["-f", "alsa", "-sample_rate", "8000", "-channels", "1",
                             "-thread_queue_size", "64", "-i", alsa_capture_device(instance)]
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning",
               "-fflags", "nobuffer", "-flags", "low_delay", *inp, *out]
        async with self._lock:
            if gen != self._gen:               # stopped or replaced meanwhile
                logger.info("Talkback start for %s dropped: the call ended meanwhile.", instance)
                return False
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            except OSError as e:
                self.state, self.last_error, self.panel = "error", f"ffmpeg: {e}", None
                logger.error("Talkback ffmpeg failed to start: %s", e)
                return False
            self._log_task = asyncio.create_task(self._pump_log(self._proc))
            self.state, self.last_error = "active", ""
        logger.info("Talkback %s -> door speaker (%s %d Hz, %s) started in %d ms",
                    instance, session.codec, session.sampling_rate, session.url,
                    int((time.monotonic() - t0) * 1000))
        return True

    async def _pump_log(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:             # started without a stderr pipe: nothing to read
            return
        shown = 0
        async for line in proc.stderr:
            text = line.decode("utf-8", "replace").rstrip()
            if not text:
                continue
            if any(p in text for p in HARMLESS_FFMPEG_LINES):
                logger.debug("talkback ffmpeg: %s", text)
            elif shown < MAX_LOGGED_WARNINGS:
                shown += 1
                logger.warning("talkback ffmpeg: %s", text)
                if shown == MAX_LOGGED_WARNINGS:
                    logger.warning("talkback ffmpeg: further messages of this session suppressed")
        rc = await proc.wait()
        if self._proc is proc and self.state == "active":
            self.panel = None                # nothing streams for that panel any more
            if rc == 0:
                self.state = "idle"          # input ended normally (test tone)
            else:
                self.state, self.last_error = "error", f"ffmpeg exited ({rc})"
                logger.error("Talkback ffmpeg exited unexpectedly (code %s)", rc)

    async def stop(self, panel: str | None = None) -> None:
        """Stop talking to the door. With panel: only if that panel still owns the
        session (a stop queued behind a newer call must not end that call's audio)."""
        async with self._lock:
            if panel is not None and self.panel != panel:
                return
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        self._gen += 1                       # a start still waiting for Protect gives up
        proc, self._proc = self._proc, None
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):   # ended by itself in the meantime
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 2.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()
            logger.info("Talkback stopped.")
        if self._log_task:
            self._log_task.cancel()
            self._log_task = None
        if self.state in ("active", "starting"):
            self.state = "idle"
        self.panel = None

    async def test_tone(self, client: ProtectClient | None, camera_id: str,
                        gain_db: float = 0.0, seconds: float = 1.5) -> bool:
        """Play a short 880 Hz tone on the door speaker (setup check)."""
        tone = ["-re", "-f", "lavfi", "-t", str(seconds), "-i",
                "sine=frequency=880:sample_rate=8000,volume=0.4"]
        ok = await self.start("g1", client, camera_id, gain_db, input_args=tone)
        proc = self._proc
        if ok and proc:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), seconds + 5)
            async with self._lock:
                if self._proc is proc:      # not if a real call took the speaker meanwhile
                    await self._stop_locked()
        return ok
