"""Print the bridge config as shell-safe export lines.

Used by the shell scripts instead of `source`-ing the config file, so a
value can never execute shell code:   eval "$(python3 config_export.py)"
"""
import os
import shlex
import sys

from dotenv import dotenv_values

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from settings import CONFIG_FILE, DEFAULTS, VIDEO_PROFILES, clean  # noqa: E402

values = dotenv_values(CONFIG_FILE) if os.path.exists(CONFIG_FILE) else {}
SECRET_KEYS = {"PROTECT_API_KEY"}   # never exported to the media processes

cfg = {}
for key, default in DEFAULTS.items():
    val = values.get(key)
    if val is None:
        val = os.getenv(key, default)
    cfg[key] = val or ""
clean(cfg)

for key, val in cfg.items():
    if key not in SECRET_KEYS:
        print(f"export {key}={shlex.quote(val)}")

# derived video parameters for ffmpeg_loopback.sh / start_baresip.sh
p = VIDEO_PROFILES[cfg["VIDEO_PROFILE"]]
print(f"export VIDEO_W={p['width']}")
print(f"export VIDEO_H={p['height']}")
print(f"export VIDEO_BITRATE={p['bitrate']}")
