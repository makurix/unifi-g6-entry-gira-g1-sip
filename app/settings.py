"""Shared defaults for the Python app and the shell scripts."""
import os

from dotenv import dotenv_values

VERSION = "1.0.0"

CONFIG_FILE = os.getenv("GIRA_CONFIG_FILE", "/data/config.env")

DEFAULTS = {
    # UniFi Protect Integration API (local console, API key from "Integrations")
    "PROTECT_HOST": "",               # address of the console that runs Protect
    "PROTECT_API_KEY": "",
    "PROTECT_CAMERA_ID": "",          # G6 Entry camera id (picked in the dashboard)
    "PROTECT_STREAM_QUALITY": "medium",  # low | medium | high (stream fetched from Protect)
    "UNIFI_RTSP_URL": "",             # managed by the app: stream link fetched from Protect
    "G1_PANEL_1_SIP": "",
    "G1_PANEL_2_SIP": "",
    "LOCAL_SIP_USER": "unifi_doorbell",
    "CALL_DURATION_SEC": "30",        # ring timeout if nobody answers
    "MAX_TALK_SEC": "180",            # max call length after answering
    "VIDEO_LAYOUT": "portrait_face",  # portrait_face | portrait_full
    "VIDEO_CROP_TOP": "0.15",         # portrait_face: start of the crop (share of image height)
    "VIDEO_PROFILE": "vga",           # vga | qvga (see VIDEO_PROFILES)
    "VIDEO_FPS": "15",
    "TALKBACK_ENABLED": "true",       # G1 microphone -> door speaker
    "TALKBACK_GAIN_DB": "0",          # volume change for the door speaker (dB)
    "DEBUG_LOGGING": "false",
    "BARESIP_1_CTRL": "127.0.0.1:4444",
    "BARESIP_2_CTRL": "127.0.0.1:4445",
}

VIDEO_LAYOUTS = ("portrait_face", "portrait_full")
STREAM_QUALITIES = ("low", "medium", "high")

# Video sent to the Gira G1. The G1 (1st gen: 1 GHz single core, 800x480 display)
# copes best with the sizes Gira/2N use for SIP door stations: H.264 Baseline,
# VGA 640x480 or QVGA 320x240, ~15 fps.
VIDEO_PROFILES = {
    "vga":  {"width": 640, "height": 480, "bitrate": 512000,
             "label": "VGA 640x480 · 512 kbit/s (recommended)"},
    "qvga": {"width": 320, "height": 240, "bitrate": 256000,
             "label": "QVGA 320x240 · 256 kbit/s (fastest)"},
}


def clean(cfg: dict) -> dict:
    """Replace values that are no longer valid (e.g. options removed in an update)."""
    if cfg.get("VIDEO_PROFILE") not in VIDEO_PROFILES:
        cfg["VIDEO_PROFILE"] = DEFAULTS["VIDEO_PROFILE"]
    if cfg.get("VIDEO_LAYOUT") not in VIDEO_LAYOUTS:
        cfg["VIDEO_LAYOUT"] = DEFAULTS["VIDEO_LAYOUT"]
    if cfg.get("PROTECT_STREAM_QUALITY") not in STREAM_QUALITIES:
        cfg["PROTECT_STREAM_QUALITY"] = DEFAULTS["PROTECT_STREAM_QUALITY"]
    return cfg


def load() -> dict:
    """The config for the web app and the shell scripts alike.
    Precedence: config file > process environment > defaults."""
    file_values = dotenv_values(CONFIG_FILE) if os.path.exists(CONFIG_FILE) else {}
    cfg = {}
    for key, default in DEFAULTS.items():
        val = file_values.get(key)
        if val is None:
            val = os.getenv(key, default)
        cfg[key] = (val or "").strip()
    cfg["DEBUG_LOGGING"] = cfg["DEBUG_LOGGING"].lower()
    return clean(cfg)
