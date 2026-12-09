#!/usr/bin/env bash
# -------------------------------------------------------------------
# One-time host setup on the Raspberry Pi (Raspberry Pi OS, 64-bit).
#
# A container cannot bring its own kernel modules, so the Pi itself must
# provide the two virtual cameras (v4l2loopback) and the ALSA loopback
# sound card (snd-aloop). Everything else runs in the Docker container.
#
#   sudo bash host-setup.sh
# -------------------------------------------------------------------
set -euo pipefail

if [ "$EUID" -ne 0 ]; then
    echo "Please run as root: sudo bash host-setup.sh"
    exit 1
fi

echo "=== 1/3 Kernel headers + v4l2loopback ==="
apt-get update
apt-get install -y "linux-headers-$(uname -r)" \
    || echo "NOTE: linux-headers-$(uname -r) not found - DKMS may already have headers or will fail below."
# Raspberry Pi OS: the headers meta package follows every kernel update. Without it
# the next "apt upgrade" installs a new kernel for which the virtual cameras cannot
# be rebuilt -> no video after the reboot.
case "$(uname -r)" in
    *-rpi-2712) HEADERS_META=linux-headers-rpi-2712 ;;   # Pi 5
    *-rpi-v8)   HEADERS_META=linux-headers-rpi-v8 ;;     # Pi 4
    *)          HEADERS_META="" ;;
esac
if [ -n "$HEADERS_META" ] && apt-cache show "$HEADERS_META" >/dev/null 2>&1; then
    apt-get install -y "$HEADERS_META"
fi
apt-get install -y v4l2loopback-dkms

echo "=== 2/3 Module options and autoload ==="
cat > /etc/modprobe.d/v4l2loopback.conf <<CONF
options v4l2loopback video_nr=98,99 exclusive_caps=0 max_openers=4
CONF
cat > /etc/modules-load.d/gira.conf <<CONF
v4l2loopback
snd-aloop
CONF

echo "=== 3/3 Load modules now ==="
if lsmod | grep -q '^v4l2loopback'; then
    modprobe -r v4l2loopback 2>/dev/null || echo "v4l2loopback busy - new options apply after reboot"
fi
modprobe v4l2loopback
modprobe snd-aloop

ok=1
for dev in /dev/video98 /dev/video99; do
    if [ -e "$dev" ]; then echo "OK  $dev"; else echo "ERR $dev missing"; ok=0; fi
done
if grep -q Loopback /proc/asound/cards; then echo "OK  ALSA Loopback card"; else echo "ERR ALSA Loopback card missing"; ok=0; fi

[ "$ok" = 1 ] && echo "Host is ready. Start the stack: docker compose up -d --build" || { echo "Host setup incomplete - see errors above (a reboot may help)."; exit 1; }
