#!/bin/bash
# mesh agent installer for a LINUX node (the macOS one is install.sh).
#
#   sudo bash install-linux.sh
#
# Expects the enrollment output from `mesh enroll <name>` already written to /etc/wg-mesh:
#   agent.json  wgmm.conf  priv.key  pub.key   (plus wg-agent.py, copied by this script)
#
# Installs wireguard + nftables, runs the agent as a systemd unit, and lets it bring the
# interface up. Outbound only: the node registers with the broker and hole-punches, so nothing
# has to be opened on a cloud firewall beyond the WireGuard port it already dials out on.
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "Run with sudo:  sudo bash $0"; exit 1; }

WGDIR=/etc/wg-mesh
SRC="$(cd "$(dirname "$0")" && pwd)"

for f in agent.json wgmm.conf priv.key; do
  [ -f "$WGDIR/$f" ] || { echo "missing $WGDIR/$f — run \`mesh enroll <name>\` and write its output there first"; exit 1; }
done

echo "== packages =="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq wireguard-tools nftables >/dev/null

# The installer is normally run from a checkout, but it also ships next to the config on the
# node itself — in which case source and destination are the same file.
[ "$SRC/wg-agent.py" -ef "$WGDIR/wg-agent.py" ] || install -m 0700 "$SRC/wg-agent.py" "$WGDIR/wg-agent.py"
chmod 700 "$WGDIR"; chmod 600 "$WGDIR/priv.key" "$WGDIR/agent.json" "$WGDIR/wgmm.conf"

# wg-quick wants the interface name to be the config's basename.
install -m 600 "$WGDIR/wgmm.conf" /etc/wireguard/wgmm.conf

cat > /etc/systemd/system/wg-mesh-agent.service <<UNIT
[Unit]
Description=WireGuard mesh agent (broker registration + hole punching + link ACL)
After=network-online.target nftables.service
Wants=network-online.target

[Service]
Type=simple
Environment=WG_AGENT_CONF=$WGDIR/agent.json
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/usr/bin/python3 $WGDIR/wg-agent.py
Restart=always
RestartSec=10
StandardOutput=append:/var/log/wg-agent.log
StandardError=append:/var/log/wg-agent.log

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now wg-mesh-agent.service
sleep 8
echo "== status =="
systemctl is-active wg-mesh-agent.service
wg show 2>/dev/null | head -20 || true
tail -12 /var/log/wg-agent.log 2>/dev/null || true
echo "--- authorize it from the admin machine:  mesh link <admin-device> <name>  (and the reverse) ---"
