"""The shell scripts of the container, run without hardware.

feed_reader is taken from scripts/ffmpeg_loopback.sh itself (like build_filter in
test_ffmpeg_filter.py); start_baresip.sh runs for real with a stub baresip and
the stub/real tools pointed to temporary directories.
"""
import configparser
import contextlib
import fnmatch
import os
import re
import select
import signal
import subprocess
import sys
import time

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FFMPEG_SH = os.path.join(ROOT, "scripts", "ffmpeg_loopback.sh")
BARESIP_SH = os.path.join(ROOT, "scripts", "start_baresip.sh")


def _script_part(path: str, pattern: str) -> str:
    m = re.search(pattern, open(path).read(), re.S | re.M)
    assert m, f"{pattern!r} not found in {os.path.basename(path)}"
    return m.group(0)


def _stub(path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


# --- ffmpeg_loopback.sh: feed_reader ---------------------------------------

def _block(frame: int, speed: str = "1.01x") -> str:
    """One FFmpeg -progress block (shortened to the fields that matter)."""
    return (f"frame={frame}\nfps=0.00\nbitrate=N/A\nout_time_us=0\n"
            f"speed={speed}\nprogress=continue\n")


def run_feed_reader(tmp_path, frames: list[int]) -> str | None:
    """Pipe one -progress block per frame count into feed_reader; returns the stats file."""
    func = _script_part(FFMPEG_SH, r"^feed_reader\(\) \{.*?^\}$")
    feed = tmp_path / "feed.stats"
    env = dict(os.environ, FEED_FILE=str(feed), VIDEO_FPS="15")
    p = subprocess.Popen(["bash", "-c", func + "\nfeed_reader"], env=env, text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    for n in frames:
        p.stdin.write(_block(n))
        p.stdin.flush()
        time.sleep(0.02)        # time between blocks: the rate is computed from it
    p.stdin.close()
    assert p.wait(timeout=10) == 0
    return feed.read_text() if feed.exists() else None


def test_feed_reader_writes_nothing_before_the_first_frame(tmp_path):
    # FFmpeg reports progress while it is still connecting: no stats, no "live" stream
    assert run_feed_reader(tmp_path, [0, 0, 0]) is None


def test_feed_reader_writes_the_rate_once_frames_arrive(tmp_path):
    stats = run_feed_reader(tmp_path, [0, 0, 3, 6])
    assert stats is not None
    assert re.fullmatch(r"fps=\d+\.\d\nspeed=1\.01x\nframes=6\n", stats), stats
    assert not (tmp_path / "feed.stats.tmp").exists()


@pytest.mark.parametrize("realtime", ["1700000000.123456", "1700000000,123456"])
def test_feed_reader_clock_handles_decimal_point_and_comma(realtime):
    # EPOCHREALTIME uses the locale's decimal separator (LC_NUMERIC=de_DE -> comma).
    # No comma locale is installed here, so the parsing line is run with a plain variable.
    line = _script_part(FFMPEG_SH, r'^\s*now="\$\{EPOCHREALTIME[^"]*\}"$').strip()
    out = subprocess.run(["bash", "-c", f"unset EPOCHREALTIME; EPOCHREALTIME='{realtime}'\n"
                          f"{line}\necho \"$now\""], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "1700000000123456"


# --- ffmpeg_loopback.sh: main loop with a stub FFmpeg ------------------------

def _read_line(p, timeout: float) -> str:
    """Next stdout line of p, or "" after the timeout."""
    end = time.monotonic() + timeout
    buf = b""
    fd = p.stdout.fileno()
    while not buf.endswith(b"\n"):
        left = end - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            return ""
        chunk = os.read(fd, 1)
        if not chunk:
            break
        buf += chunk
    return buf.decode(errors="replace").strip()


def _start_loopback(tmp_path, py: str):
    out1, out2 = tmp_path / "video98", tmp_path / "video99"
    out1.touch()
    out2.touch()
    env = dict(os.environ, APP_DIR=str(tmp_path), PY=py,
               PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}",
               VIDEO_OUT_G1=str(out1), VIDEO_OUT_G2=str(out2),
               GIRA_FEED_FILE=str(tmp_path / "feed.stats"))
    return subprocess.Popen(["bash", FFMPEG_SH], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)


def _stop(p):
    with contextlib.suppress(ProcessLookupError):
        os.killpg(p.pid, signal.SIGTERM)
    p.wait(timeout=10)


def test_loopback_retries_when_config_export_fails(tmp_path):
    p = _start_loopback(tmp_path, "/bin/false")
    try:
        line = _read_line(p, 5)
    finally:
        _stop(p)
    assert line.startswith("ERROR:") and "config_export.py failed" in line, line


def test_loopback_stats_are_complete_when_ffmpeg_exit_is_logged(tmp_path):
    # The reader of the old run is waited for: once "FFmpeg exited" is logged, the
    # stats file is final and cannot be written again after the next run removed it.
    (tmp_path / "bin").mkdir()
    _stub(tmp_path / "bin" / "ffmpeg",
          "for n in 0 0 15 30 45; do\n"
          "  printf 'frame=%s\\nspeed=1.0x\\nprogress=continue\\n' $n >&3; sleep 0.05\n"
          "done\n"
          "printf 'frame=60\\nspeed=1.0x\\nprogress=end\\n' >&3; exit 1")
    py = _stub(tmp_path / "py", "echo 'export UNIFI_RTSP_URL=rtsp://stub/cam'")
    p = _start_loopback(tmp_path, py)
    try:
        lines = [_read_line(p, 10) for _ in range(2)]
        stats = (tmp_path / "feed.stats").read_text() if (tmp_path / "feed.stats").exists() else ""
    finally:
        _stop(p)
    assert lines[0].startswith("Starting FFmpeg"), lines
    assert lines[1].startswith("FFmpeg exited (code 1"), lines
    assert "frames=60\n" in stats, stats


# --- start_baresip.sh --------------------------------------------------------

EXPECTED = {
    "g1": {"sip": "5060", "ctrl": "4444", "video": "/dev/video98", "rtp": "10000-10099",
           "talkback": "plughw:Loopback,0,1"},
    "g2": {"sip": "5062", "ctrl": "4445", "video": "/dev/video99", "rtp": "10100-10199",
           "talkback": "plughw:Loopback,0,2"},
}


def run_baresip_sh(tmp_path, instance: str, py: str = sys.executable, rtsp_url: str = "",
                   aplay: str = "exit 0", modules: bool = True):
    """start_baresip.sh with a stub baresip (records its arguments), a stub aplay and a
    module folder of its own - the test must not depend on a baresip installed on the
    host (the CI runner has none)."""
    cfg = tmp_path / "config.env"
    cfg.write_text(f"UNIFI_RTSP_URL='{rtsp_url}'\nTALKBACK_ENABLED='true'\n"
                   "VIDEO_PROFILE='vga'\nVIDEO_FPS='15'\nLOCAL_SIP_USER='unifi_doorbell'\n")
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    _stub(bindir / "aplay", aplay)
    baresip = _stub(tmp_path / "baresip", f'echo "$@" > "{tmp_path}/baresip.args"')
    moddir = tmp_path / "modules"
    moddir.mkdir(exist_ok=True)
    if modules:
        (moddir / "g711.so").write_bytes(b"")
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path),
           "APP_DIR": os.path.join(ROOT, "app"), "PY": py, "DATA_DIR": str(tmp_path / "data"),
           "BARESIP_BIN": baresip, "GIRA_CONFIG_FILE": str(cfg),
           "BARESIP_MODULE_PATH": str(moddir)}
    t0 = time.monotonic()
    p = subprocess.run(["bash", BARESIP_SH, instance], env=env, capture_output=True,
                       text=True, timeout=30)
    return p, time.monotonic() - t0


@pytest.mark.parametrize("instance", ["g1", "g2"])
def test_start_baresip_renders_config_and_accounts(tmp_path, instance):
    p, took = run_baresip_sh(tmp_path, instance)
    assert p.returncode == 0, p.stdout + p.stderr
    # no stream configured -> no waiting for FFmpeg (that loop takes up to 10 s)
    assert took < 5, f"took {took:.1f}s"
    conf_dir = tmp_path / "data" / "baresip" / instance
    conf = (conf_dir / "config").read_text()
    exp = EXPECTED[instance]
    assert not re.search(r"@[A-Z_]+@", conf), re.findall(r"@[A-Z_]+@", conf)
    assert re.search(rf"^sip_listen\s+0\.0\.0\.0:{exp['sip']}$", conf, re.M)
    assert re.search(rf"^ctrl_tcp_listen\s+127\.0\.0\.1:{exp['ctrl']}$", conf, re.M)
    assert re.search(rf"^video_source\s+v4l2,{exp['video']}$", conf, re.M)
    assert re.search(rf"^rtp_ports\s+{exp['rtp']}$", conf, re.M)
    assert re.search(rf"^audio_player\s+alsa,{exp['talkback']}$", conf, re.M)
    assert re.search(r"^module_path\s+/\S+$", conf, re.M)
    accounts = (conf_dir / "accounts").read_text().strip()
    assert accounts.startswith('"Doorbell" <sip:unifi_doorbell@127.0.0.1>')
    for part in ("answermode=auto", "audio_codecs=PCMU/8000/1", "video_codecs=H264"):
        assert part in accounts.split(";"), accounts
    assert (tmp_path / "baresip.args").read_text().split() == ["-T", "-c", "-f", str(conf_dir)]


def test_start_baresip_instances_use_separate_rtp_ports(tmp_path):
    ranges = []
    for instance in ("g1", "g2"):
        run_baresip_sh(tmp_path, instance)
        conf = (tmp_path / "data" / "baresip" / instance / "config").read_text()
        lo, hi = map(int, re.search(r"^rtp_ports\s+(\d+)-(\d+)$", conf, re.M).groups())
        assert 10000 <= lo < hi <= 10199       # inside the documented firewall rule
        ranges.append(range(lo, hi + 1))
    assert not set(ranges[0]) & set(ranges[1])


def test_start_baresip_stops_when_config_export_fails(tmp_path):
    p, _ = run_baresip_sh(tmp_path, "g1", py="/bin/false")
    assert p.returncode != 0
    assert "ERROR" in p.stdout
    assert not (tmp_path / "baresip.args").exists(), "baresip started without configuration"


def test_start_baresip_retries_the_talkback_probe(tmp_path):
    # the first probe fails (device briefly busy), the second one works
    count = tmp_path / "aplay.count"
    p, _ = run_baresip_sh(tmp_path, "g1", aplay=f'echo x >> "{count}"\n'
                          f'[ "$(wc -l < "{count}")" -ge 2 ]')
    assert p.returncode == 0, p.stdout + p.stderr
    conf = (tmp_path / "data" / "baresip" / "g1" / "config").read_text()
    assert re.search(r"^audio_player\s+alsa,plughw:Loopback,0,1$", conf, re.M), p.stdout
    assert "WARNING" not in p.stdout


def test_start_baresip_falls_back_without_talkback_channel(tmp_path):
    count = tmp_path / "aplay.count"
    p, _ = run_baresip_sh(tmp_path, "g2", aplay=f'echo x >> "{count}"; exit 1')
    assert p.returncode == 0, p.stdout + p.stderr
    conf = (tmp_path / "data" / "baresip" / "g2" / "config").read_text()
    assert re.search(r"^audio_player\s+alsa,null$", conf, re.M)
    assert "talking to the door disabled for g2" in p.stdout
    assert len(count.read_text().splitlines()) == 3


# --- container setup -------------------------------------------------------------

def test_logtail_starts_before_the_programs_it_follows():
    cp = configparser.RawConfigParser()
    cp.read(os.path.join(ROOT, "docker", "supervisord.conf"))
    prio = {s.split(":", 1)[1]: int(cp.get(s, "priority", fallback="999"))
            for s in cp.sections() if s.startswith("program:")}
    others = [v for k, v in prio.items() if k != "logtail"]
    assert prio["logtail"] < min(others), prio


def test_dockerignore_excludes_env_files_but_not_the_example():
    patterns = [ln.strip().rstrip("/") for ln in open(os.path.join(ROOT, ".dockerignore"))
                if ln.strip() and not ln.startswith("#")]
    assert not any(p.startswith("!") for p in patterns)

    def ignored(path):
        # fnmatch's * also crosses "/", so it over-matches compared with Docker:
        # "not ignored" here means not ignored by Docker either
        return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(path, p.replace("**/", ""))
                   for p in patterns)

    assert not ignored("app") and not ignored("app/config.env.example")
    assert {".env", "*.env", "**/.env", "**/*.env"} <= set(patterns)


def test_start_baresip_without_modules_warns_quickly(tmp_path):
    p, took = run_baresip_sh(tmp_path, "g1", modules=False)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "WARNING: baresip modules (g711.so) not found" in p.stdout
    assert took < 5, f"took {took:.1f}s"         # no search through the whole disk


def test_module_path_is_found_without_searching_the_disk():
    script = open(BARESIP_SH).read()
    assert "find /" not in script
