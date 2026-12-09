#!/usr/bin/env bash
# -------------------------------------------------------------------
# Start one baresip instance (g1 or g2).
# Renders config + accounts into /data/baresip/<instance>/ on every start.
# -------------------------------------------------------------------
set -u
INSTANCE="${1:-}"
APP_DIR="${APP_DIR:-/app}"
PY="${PY:-$APP_DIR/venv/bin/python}"
DATA_DIR="${DATA_DIR:-/data}"
BARESIP_BIN="${BARESIP_BIN:-/usr/local/bin/baresip}"

case "$INSTANCE" in
    g1) SIP_PORT=5060; CTRL_PORT=4444; VIDEO_DEV=/dev/video98; TB_SUB=1 ;;
    g2) SIP_PORT=5062; CTRL_PORT=4445; VIDEO_DEV=/dev/video99; TB_SUB=2 ;;
    *)  echo "Usage: $0 <g1|g2>"; exit 1 ;;
esac

eval "$("$PY" "$APP_DIR/config_export.py")"
LOCAL_SIP_USER="${LOCAL_SIP_USER:-unifi_doorbell}"

# Talkback channel: panel microphone -> ALSA loopback (FFmpeg forwards it to the door).
# A failing audio device makes baresip drop the whole call, so check it first and
# fall back to the null device (call works, only talking to the door is missing).
AUDIO_PLAYER="alsa,null"
TB_DEV="plughw:Loopback,0,${TB_SUB}"
if [ "${TALKBACK_ENABLED:-true}" = "true" ]; then
    if aplay -q -D "$TB_DEV" -f S16_LE -r 8000 -c 1 -s 160 /dev/zero >/dev/null 2>&1; then
        AUDIO_PLAYER="alsa,${TB_DEV}"
    else
        echo "WARNING: talkback channel $TB_DEV cannot be opened - talking to the door disabled for $INSTANCE"
    fi
fi

CONF_DIR="$DATA_DIR/baresip/$INSTANCE"
mkdir -p "$CONF_DIR"

MODULE_PATH=$(dirname "$(find /usr/local/lib /usr/lib -path '*/baresip/modules/g711.so' 2>/dev/null | head -n1)")

sed -e "s|@SIP_PORT@|$SIP_PORT|g" \
    -e "s|@CTRL_PORT@|$CTRL_PORT|g" \
    -e "s|@VIDEO_DEV@|$VIDEO_DEV|g" \
    -e "s|@MODULE_PATH@|$MODULE_PATH|g" \
    -e "s|@INSTANCE@|$INSTANCE|g" \
    -e "s|@VIDEO_FPS@|${VIDEO_FPS:-15}|g" \
    -e "s|@VIDEO_SIZE@|${VIDEO_W:-640}x${VIDEO_H:-480}|g" \
    -e "s|@VIDEO_BITRATE@|${VIDEO_BITRATE:-512000}|g" \
    -e "s|@AUDIO_PLAYER@|$AUDIO_PLAYER|g" \
    "$APP_DIR/baresip.conf.template" > "$CONF_DIR/config"

# "Doorbell": display name in the SIP From header (the G1 shows its own name for the
#   door station, so it is fixed). Must stand before the <...>, baresip knows no parameter for it.
# answermode=auto: the G1 "show video" button calls us -> answer automatically
# audio_codecs/video_codecs: offer only what the G1 uses (it requires G.711 u-law and
# H.264) - otherwise baresip also offers PCMA and H.265
cat > "$CONF_DIR/accounts" <<ACC
"Doorbell" <sip:${LOCAL_SIP_USER}@127.0.0.1>;regint=0;pubint=0;answermode=auto;audio_codecs=PCMU/8000/1;video_codecs=H264
ACC

# Give FFmpeg a moment to feed the loopback device before opening it
for _ in $(seq 1 10); do
    pgrep -f "ffmpeg.*video9" >/dev/null 2>&1 && break
    sleep 1
done

echo "Starting baresip $INSTANCE (SIP :$SIP_PORT, ctrl_tcp 127.0.0.1:$CTRL_PORT, video $VIDEO_DEV, audio out $AUDIO_PLAYER)"
# -T: timestamps in the log (call setup timing), -c: no ANSI colours
if [ "${DEBUG_LOGGING:-false}" = "true" ]; then
    exec "$BARESIP_BIN" -T -c -v -f "$CONF_DIR"
fi
exec "$BARESIP_BIN" -T -c -f "$CONF_DIR"
