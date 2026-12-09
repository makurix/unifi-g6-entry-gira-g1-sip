"""Tests for sysstats.py (Pi load figures for the dashboard)."""
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import sysstats  # noqa: E402


@pytest.mark.skipif(not os.path.exists("/proc/stat"), reason="needs Linux /proc")
def test_sample_reads_real_proc():
    s = sysstats.SysStats("/tmp")
    first = s.sample()
    assert first["cpu"] is None and first["cores"] >= 1        # CPU % needs two samples
    assert 0 < first["mem_pct"] < 100 and first["mem_total_mb"] > 0
    assert 0 <= first["disk_pct"] <= 100
    assert s.sample() is first                                  # shared within MIN_INTERVAL
    s._t -= 2                                                   # pretend 2 s passed
    time.sleep(0.05)
    second = s.sample()
    assert second is not first
    assert second["cpu"] is None or 0 <= second["cpu"] <= 100


def test_cpu_percent_from_two_samples(monkeypatch):
    samples = iter([{"cpu": (100, 1000), "cpu0": (80, 500), "cpu1": (20, 500)},
                    {"cpu": (350, 2000), "cpu0": (530, 1000), "cpu1": (70, 1000)}])
    monkeypatch.setattr(sysstats, "_cpu_times", lambda: next(samples))
    monkeypatch.setattr(sysstats, "_processes", dict)
    s = sysstats.SysStats("/tmp")
    s.sample()
    s._t -= 2
    out = s.sample()
    assert out["cpu"] == 25.0 and out["core_max"] == 90.0 and out["cores"] == 2
    assert out["warnings"] == ["one CPU core is at its limit"]


def test_process_cpu_share(monkeypatch):
    procs = iter([{7: ("Panel 1 (Baresip)", 1000, 20480)},
                  {7: ("Panel 1 (Baresip)", 1000 + sysstats.CLK_TCK, 20480)}])
    monkeypatch.setattr(sysstats, "_processes", lambda: next(procs))
    s = sysstats.SysStats("/tmp")
    s.sample()
    s._t = time.monotonic() - 2.0
    p = s.sample()["procs"][0]
    assert p["name"] == "Panel 1 (Baresip)" and p["rss_mb"] == 20
    assert 45 <= p["cpu"] <= 55            # 1 CPU-second in 2 s = 50 % of a core


def test_process_labels():
    lab = sysstats._label
    assert lab("ffmpeg", "ffmpeg -nostdin -y -progress pipe:3 -i rtsp://x") == "Camera stream (FFmpeg)"
    assert lab("ffmpeg", "ffmpeg -f alsa -i plughw:Loopback,1,1 -f rtp rtp://x") == "Talkback (FFmpeg)"
    assert lab("ffmpeg", "ffmpeg -f v4l2 -i /dev/video98 -frames:v 1") is None
    assert lab("baresip", "/usr/local/bin/baresip -T -c -f /data/baresip/g2") == "Panel 2 (Baresip)"
    assert lab("baresip", "/usr/local/bin/baresip -T -c -f /data/baresip/g1") == "Panel 1 (Baresip)"
    assert lab("uvicorn", "/app/venv/bin/python /app/venv/bin/uvicorn bridge:app") == "Dashboard"
    assert lab("bash", "bash -c echo uvicorn") is None


def test_throttle_flags():
    assert sysstats.decode_throttled("0x0") == {"now": [], "past": []}
    assert sysstats.decode_throttled("50005\n") == {"now": ["under-voltage", "throttled"],
                                                    "past": ["under-voltage", "throttled"]}
    assert sysstats.decode_throttled("garbage") is None


def test_warnings():
    w = sysstats.warnings({"cpu": 92, "core_max": 100, "mem_pct": 95, "temp_c": 83, "disk_pct": 97,
                           "throttled": {"now": ["under-voltage"], "past": []}})
    assert len(w) == 5 and w[0] == "CPU almost fully used" and "under-voltage" in w[-1]
    assert sysstats.warnings({"cpu": 20, "core_max": 40, "mem_pct": 30, "temp_c": 55,
                              "disk_pct": 40, "throttled": None}) == []


def test_restarted_process_never_shows_negative_cpu(monkeypatch):
    # same pid, new process (other start time) with fewer CPU ticks than the old one
    procs = iter([{(7, 100): ("Talkback (FFmpeg)", 5000, 10240)},
                  {(7, 900): ("Talkback (FFmpeg)", 10, 10240)}])
    monkeypatch.setattr(sysstats, "_processes", lambda: next(procs))
    s = sysstats.SysStats("/tmp")
    s.sample()
    s._t = time.monotonic() - 2.0
    assert s.sample()["procs"][0]["cpu"] is None           # new process: no share yet


def test_cpu_share_is_never_negative(monkeypatch):
    procs = iter([{(7, 100): ("Dashboard", 5000, 10240)}, {(7, 100): ("Dashboard", 4990, 10240)}])
    monkeypatch.setattr(sysstats, "_processes", lambda: next(procs))
    s = sysstats.SysStats("/tmp")
    s.sample()
    s._t = time.monotonic() - 2.0
    assert s.sample()["procs"][0]["cpu"] == 0.0


def test_meminfo_skips_odd_lines(monkeypatch):
    monkeypatch.setattr(sysstats, "_read", lambda path: "MemTotal: 1000 kB\nOdd:\nMemAvailable: 400 kB\n")
    assert sysstats._meminfo() == {"MemTotal": 1000, "MemAvailable": 400}


def test_parallel_samples_take_turns(monkeypatch):
    inside, overlap = [0], []

    def slow_cpu_times():
        inside[0] += 1
        overlap.append(inside[0])
        time.sleep(0.05)
        inside[0] -= 1
        return {"cpu": (1, 10)}

    monkeypatch.setattr(sysstats, "_cpu_times", slow_cpu_times)
    monkeypatch.setattr(sysstats, "_processes", dict)
    monkeypatch.setattr(sysstats, "MIN_INTERVAL", 0)
    s = sysstats.SysStats("/tmp")
    threads = [threading.Thread(target=s.sample) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max(overlap) == 1                                 # never two /proc scans at once
