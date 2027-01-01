#!/bin/sh
# One-click deploy of the TrustLogic edge HMI to the i.MX6ULL board
# (正点原子 ALPHA, kernel 4.1.15, no systemd -> rc.local / init.d startup).
#
# PREREQUISITES (deliberately NOT run by the build phase while the board is
# unwired): the PC must reach the board over the LAN, e.g.
#     BOARD=root@192.168.1.50
#
# Usage (from the PC, inside edge_imx6ull/):
#     ./deploy_imx6ull.sh root@192.168.1.50 [http://192.168.1.23:8000]
#
# It copies the static ARM binary + touch calibration, installs a boot hook and
# starts the HMI. Safe to re-run: the old binary is kept as edge_linux_arm.prev.
set -eu

BOARD="${1:-}"
SERVER_URL="${2:-http://192.168.1.23:8000}"

if [ -z "$BOARD" ]; then
    echo "usage: $0 user@board-ip [server-url]" >&2
    exit 2
fi
if [ ! -f out/edge_linux_arm ]; then
    echo "missing out/edge_linux_arm -- run build_and_test.ps1 first" >&2
    exit 2
fi

BIN=out/edge_linux_arm
CALIB=touch_calib.json
REMOTE_DIR=/root/trustlogic-edge

echo "==> target : $BOARD"
echo "==> server : $SERVER_URL"

echo "==> copying binary ($(wc -c < "$BIN") bytes)"
if [ -f "$CALIB" ]; then
    scp -O "$BIN" "$CALIB" "$BOARD:$REMOTE_DIR/" 2>/dev/null || {
        ssh "$BOARD" "mkdir -p $REMOTE_DIR"
        scp -O "$BIN" "$CALIB" "$BOARD:$REMOTE_DIR/"
    }
else
    ssh "$BOARD" "mkdir -p $REMOTE_DIR"
    scp -O "$BIN" "$BOARD:$REMOTE_DIR/"
fi

echo "==> installing boot hook (rc.local, replaces previous entry)"
ssh "$BOARD" "
set -eu
cd $REMOTE_DIR
if [ -f edge_linux_arm ]; then cp -f edge_linux_arm edge_linux_arm.old 2>/dev/null || true; fi
chmod +x edge_linux_arm
# Kill a previously running instance so the binary can be replaced.
killall edge_linux_arm 2>/dev/null || true

# Startup entry: no systemd on this rootfs, so use /etc/rc.local.
RC=/etc/rc.local
if [ ! -f \$RC ]; then
  printf '#!/bin/sh\nexit 0\n' > \$RC
  chmod +x \$RC
fi
# Remove any old line, then insert before the final exit.
grep -v 'trustlogic-edge' \$RC > \$RC.tmp || true
printf 'cd $REMOTE_DIR && SERVER_URL=$SERVER_URL nohup ./edge_linux_arm -server $SERVER_URL -fb /dev/fb0 -v >/var/log/trustlogic-edge.log 2>&1 &\n' >> \$RC.tmp
printf 'exit 0\n' >> \$RC.tmp
mv \$RC.tmp \$RC
chmod +x \$RC

# Start it right now as well.
nohup ./edge_linux_arm -server $SERVER_URL -fb /dev/fb0 -v >/var/log/trustlogic-edge.log 2>&1 &
echo \"==> started, pid \$!\"
"

echo "==> verifying framebuffer + log"
ssh "$BOARD" "sleep 2; cat /sys/class/graphics/fb0/virtual_size /sys/class/graphics/fb0/bits_per_pixel 2>/dev/null; echo '--- log ---'; tail -n 15 /var/log/trustlogic-edge.log 2>/dev/null || true"

echo "==> done. Screenshot hint: cat /dev/fb0 | ... (or reboot to confirm autostart)"
