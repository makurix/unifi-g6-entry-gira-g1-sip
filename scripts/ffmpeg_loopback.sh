#!/usr/bin/env bash
# -------------------------------------------------------------------
# RTSP (UniFi Protect) -> v4l2loopback (/dev/video98 + /dev/video99)
#                      -> ALSA loopback (camera audio)
#                      -> frame-rate stats (tmpfs, for the dashboard)
# Runs permanently so a call starts with video within ~1 s.
# Restarts FFmpeg itself (fast, constant backoff) instead of relying on
# supervisord's growing backoff during long camera outages.
# -------------------------------------------------------------------
set -u
APP_DIR="${APP_DIR:-/app}"
PY="${PY:-$APP_DIR/venv/bin/python}"
VIDEO_OUT_G1="${VIDEO_OUT_G1:-/dev/video98}"
VIDEO_OUT_G2="${VIDEO_OUT_G2:-/dev/video99}"
AUDIO_OUT="${AUDIO_OUT:-hw:Loopback,0,0}"
VIDEO_OUT_FMT="${VIDEO_OUT_FMT:-v4l2}"        # overridable for tests only
AUDIO_OUT_FMT="${AUDIO_OUT_FMT:-alsa}"
FEED_FILE="${GIRA_FEED_FILE:-/run/gira/feed.stats}"   # live fps/speed for the dashboard
RTSP_TIMEOUT_US="${RTSP_TIMEOUT_US:-5000000}"   # stalled stream -> exit after 5 s

# Fails (non-zero) if config_export.py fails: eval of its empty output would
# otherwise silently run with the built-in defaults.
load_config() {
    local out
    out="$("$PY" "$APP_DIR/config_export.py")" || return 1
    eval "$out"
}

build_filter() {
    local crop_top="${VIDEO_CROP_TOP:-0.15}"
    local w="${VIDEO_W:-640}" h="${VIDEO_H:-480}"
    case "${VIDEO_LAYOUT:-portrait_face}" in
        portrait_full)
            # whole picture, fitted in and centred with black bars
            # (also works for a landscape camera: then the bars are at top and bottom)
            echo "scale=${w}:${h}:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=${w}:${h}:trunc((ow-iw)/4)*2:trunc((oh-ih)/4)*2:black" ;;
        *)
            # G6 Entry (portrait): band in the output aspect ratio at face height
            # (4:3 for VGA/QVGA keeps more of the person than 16:9). The min() keep the
            # band inside the picture for any camera, also a landscape one.
            echo "crop=w='trunc(min(iw,ih*${w}/${h})/2)*2':h='trunc(min(ih,iw*${h}/${w})/2)*2':x='trunc((iw-ow)/4)*2':y='trunc(min(ih-oh,ih*${crop_top})/2)*2',scale=${w}:${h}" ;;
    esac
}

# Reads FFmpeg's -progress blocks and writes the *current* frame rate of the
# video sent to the panels (not FFmpeg's since-start average) plus the speed.
# A speed below 1.0x means FFmpeg cannot keep up -> the G1 gets a stuttering picture.
feed_reader() {
    local line frame=0 speed="" prev_f="" prev_t="" now dt fps10 warned=0
    local min10=$(( ${VIDEO_FPS:-15} * 8 ))     # warn below 80 % of the target rate
    while IFS= read -r line; do
        case "$line" in
            frame=*) frame="${line#frame=}" ;;
            speed=*) speed="${line#speed=}" ;;
            progress=*)
                # microseconds; the separator follows LC_NUMERIC ("." or ",")
                now="${EPOCHREALTIME//[.,]/}"
                # no stats before the first frame: an early block with frame=0 would
                # write fps=0.0 and the stream would look live without a picture
                if [ -n "$prev_t" ] && [ "$frame" -gt 0 ] 2>/dev/null; then
                    dt=$(( now - prev_t ))
                    if [ "$dt" -gt 0 ]; then
                        fps10=$(( (frame - prev_f) * 10000000 / dt ))
                        printf 'fps=%d.%d\nspeed=%s\nframes=%s\n' "$((fps10 / 10))" "$((fps10 % 10))" \
                            "${speed// /}" "$frame" > "$FEED_FILE.tmp" && mv -f "$FEED_FILE.tmp" "$FEED_FILE"
                        # not for the first interval with frames: it includes the stream start
                        if [ "$prev_f" -gt 0 ] && [ "$fps10" -lt "$min10" ] && [ "${now:0:-6}" -ge "$warned" ]; then
                            echo "WARNING: video to the panels only $((fps10 / 10)).$((fps10 % 10)) fps (target ${VIDEO_FPS:-15}, speed ${speed// /}) - FFmpeg cannot keep up with the camera stream"
                            warned=$(( ${now:0:-6} + 30 ))
                        fi
                    fi
                fi
                prev_f="$frame"; prev_t="$now" ;;
        esac
    done
}

trap 'kill -TERM "$FFPID" 2>/dev/null; wait "$FFPID" 2>/dev/null; exit 0' TERM INT
FFPID=""
FEED_PID=""

while true; do
    if ! load_config; then
        echo "ERROR: cannot read the configuration ($APP_DIR/config_export.py failed) - retrying in 10s"
        sleep 10 & wait $!
        continue
    fi
    if [ -z "${UNIFI_RTSP_URL:-}" ]; then
        echo "Waiting for the RTSP URL to be configured in the web dashboard..."
        sleep 10 & wait $!
        continue
    fi
    missing=0
    for dev in "$VIDEO_OUT_G1" "$VIDEO_OUT_G2"; do
        [ -e "$dev" ] || { echo "ERROR: $dev missing - run host-setup.sh on the Pi."; missing=1; }
    done
    if [ "$missing" = 1 ]; then sleep 30 & wait $!; continue; fi

    VF="$(build_filter)"
    # -nostats: no "frame=... fps=..." line every 2 s in the log (that is ~40,000
    # lines a day written to the SD card); the dashboard gets the rate via -progress.
    LOG_LEVEL="warning"
    QUIET=(-nostats)
    if [ "${DEBUG_LOGGING:-false}" = "true" ]; then LOG_LEVEL="verbose"; QUIET=(); fi

    # fps first: crop and scale then only work on the frames that are sent (a 30 fps
    # camera stream at 15 fps output = half the scaling work).
    # No low-rate side output (e.g. a 0.5 fps preview) in this process: FFmpeg 7's
    # scheduler keeps all outputs in step, so it would release the panel video in
    # 2-second bursts. The dashboard grabs its preview from /dev/video98 instead.
    GRAPH="[0:v]fps=${VIDEO_FPS:-15},${VF},setsar=1,split=2[v1][v2]"

    echo "Starting FFmpeg: ${PROTECT_STREAM_QUALITY:-medium} stream, layout=${VIDEO_LAYOUT:-portrait_face} ${VIDEO_W:-640}x${VIDEO_H:-480}@${VIDEO_FPS:-15} -> $VIDEO_OUT_G1 + $VIDEO_OUT_G2, audio -> $AUDIO_OUT"
    started=$(date +%s)
    # stale stats from the previous run must not look "live"
    rm -f "$FEED_FILE" 2>/dev/null
    STATS_ARGS=()
    if [ -w "$(dirname "$FEED_FILE")" ]; then
        STATS_ARGS=(-stats_period 2 -progress pipe:3)
        exec 3> >(feed_reader)
        FEED_PID=$!
    fi
    # Decoder threads. "low_delay" keeps the delay minimal but limits the HEVC decoder
    # to one CPU core - plenty for the low/medium stream. The high stream needs more
    # than one core: decode on 3 cores instead (costs about 2 frames = 70 ms of delay;
    # the 4th core stays free for the H.264 encoder during a call).
    if [ "${PROTECT_STREAM_QUALITY:-medium}" = "high" ]; then
        DEC_ARGS=(-threads 3)
    else
        DEC_ARGS=(-flags low_delay)
    fi
    # -y: never stop at an "overwrite?" prompt on restart
    ffmpeg -nostdin -y -hide_banner -loglevel "$LOG_LEVEL" "${QUIET[@]}" "${STATS_ARGS[@]}" \
        -rtsp_transport tcp -timeout "$RTSP_TIMEOUT_US" \
        -probesize 500000 -analyzeduration 500000 \
        -fflags nobuffer "${DEC_ARGS[@]}" \
        -i "$UNIFI_RTSP_URL" \
        -filter_complex "$GRAPH" \
        -map "[v1]" -pix_fmt yuv420p -f "$VIDEO_OUT_FMT" "$VIDEO_OUT_G1" \
        -map "[v2]" -pix_fmt yuv420p -f "$VIDEO_OUT_FMT" "$VIDEO_OUT_G2" \
        -map "0:a:0?" -acodec pcm_s16le -ar 8000 -ac 1 -f "$AUDIO_OUT_FMT" "$AUDIO_OUT" &
    FFPID=$!
    wait "$FFPID"
    rc=$?
    exec 3>&- 2>/dev/null
    # The stats reader ends on EOF. Wait for it (bounded) so a late write of the old
    # run cannot recreate the stats file after the next run has removed it.
    if [ -n "$FEED_PID" ]; then
        for _ in $(seq 20); do          # at most ~2 s
            kill -0 "$FEED_PID" 2>/dev/null || break
            sleep 0.1
        done
        kill -0 "$FEED_PID" 2>/dev/null && kill "$FEED_PID" 2>/dev/null   # still hanging
        wait "$FEED_PID" 2>/dev/null
        FEED_PID=""
    fi
    ran=$(( $(date +%s) - started ))
    delay=2
    [ "$ran" -lt 10 ] && delay=5     # failing immediately (camera/NVR down): don't hammer it
    echo "FFmpeg exited (code $rc after ${ran}s) - restarting in ${delay}s"
    sleep "$delay" & wait $!
done
