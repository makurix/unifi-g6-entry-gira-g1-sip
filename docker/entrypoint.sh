#!/usr/bin/env bash
# Runs as root: prepares /data and device permissions, then starts supervisord,
# which runs ffmpeg, baresip and the web app as the unprivileged user "bridge".
set -e
mkdir -p /data/logs /data/baresip/g1 /data/baresip/g2 /run/gira /run/supervisor

if [ ! -f /data/config.env ]; then
    cp /app/config.env.example /data/config.env
    echo "Created /data/config.env - configure the bridge in the web dashboard (port ${WEB_PORT})."
fi
chmod 600 /data/config.env
rm -f /data/logs/webhook_bridge.log*      # log of the web app before it was renamed to "bridge"

# Give "bridge" the groups that own the passed-through devices (GIDs come from the host)
for dev in /dev/video98 /dev/video99 /dev/snd/*; do
    [ -e "$dev" ] || continue
    gid=$(stat -c %g "$dev")
    [ "$gid" = 0 ] && continue
    grp=$(getent group "$gid" | cut -d: -f1)
    if [ -z "$grp" ]; then grp="hostdev$gid"; groupadd -g "$gid" "$grp"; fi
    id -nG bridge | tr ' ' '\n' | grep -qx "$grp" || usermod -aG "$grp" bridge
done
chown -R bridge:bridge /data /run/gira

# Host prerequisites (kernel modules live on the host, not in the container)
for dev in /dev/video98 /dev/video99; do
    [ -e "$dev" ] || echo "WARNING: $dev not found - run host-setup.sh on the Pi and recreate the container."
done
# (/proc/asound is masked inside Docker containers -> ask ALSA itself)
if ! aplay -l 2>/dev/null | grep -q "Loopback"; then
    echo "WARNING: ALSA loopback card missing - run host-setup.sh on the Pi (snd-aloop)."
fi

exec /usr/bin/supervisord -n -c /etc/supervisor/gira.conf
