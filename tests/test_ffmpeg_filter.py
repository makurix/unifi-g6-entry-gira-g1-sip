"""The video filter of scripts/ffmpeg_loopback.sh, run through a real FFmpeg.

build_filter is taken from the script itself, so the test checks exactly what the
container runs: every layout and profile must give the panel size, for the G6 Entry
(portrait) and for landscape cameras alike.
"""
import os
import re
import shutil
import subprocess

import pytest

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "ffmpeg_loopback.sh")
pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def _script_part(pattern: str) -> str:
    m = re.search(pattern, open(SCRIPT).read(), re.S | re.M)
    assert m, f"{pattern!r} not found in ffmpeg_loopback.sh"
    return m.group(0)


def build_filter(layout: str, w: int, h: int, crop_top: str = "0.15") -> str:
    func = _script_part(r"^build_filter\(\) \{.*?^\}$")
    env = dict(os.environ, VIDEO_LAYOUT=layout, VIDEO_W=str(w), VIDEO_H=str(h),
               VIDEO_CROP_TOP=crop_top)
    out = subprocess.run(["bash", "-c", func + "\nbuild_filter"], env=env,
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


def graph(vf: str, fps: int = 15) -> str:
    """The script's filter graph line, with the variables filled in."""
    line = _script_part(r'^\s*GRAPH="[^"]*"$').strip()
    line = line[len('GRAPH="'):-1]
    return line.replace("${VIDEO_FPS:-15}", str(fps)).replace("${VF}", vf)


def run(src: str, vf: str) -> tuple[str, str]:
    """Frame size reaching the panels (output v1) and FFmpeg's error output."""
    g = graph(vf) + ";[v2]nullsink"
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-f", "lavfi", "-i",
         f"testsrc2=size={src}:rate=30", "-frames:v", "3", "-filter_complex", g,
         "-map", "[v1]", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"],
        capture_output=True)
    err = p.stderr.decode(errors="replace")
    m = re.search(r"Stream #0:0: Video: rawvideo.*?, (\d+x\d+)", err)
    return (m.group(1) if m else ""), (err if p.returncode else "")


@pytest.mark.parametrize("src", ["720x960", "360x480", "1536x2048",   # G6 Entry (portrait)
                                 "1280x720", "1920x1080", "640x480"])  # other cameras
@pytest.mark.parametrize("layout", ["portrait_face", "portrait_full"])
@pytest.mark.parametrize("w,h", [(640, 480), (320, 240)])
def test_every_camera_gives_the_panel_size(src, layout, w, h):
    size, err = run(src, build_filter(layout, w, h))
    assert not err, err[-600:]
    assert size == f"{w}x{h}"


@pytest.mark.parametrize("crop_top", ["0", "0.15", "0.5"])
def test_face_band_stays_inside_the_picture(crop_top):
    size, err = run("720x960", build_filter("portrait_face", 640, 480, crop_top))
    assert not err and size == "640x480"


def test_frame_rate_is_reduced_before_scaling():
    # crop/scale run only on the frames actually sent to the panels
    assert graph("VF").startswith("[0:v]fps=15,VF,")
