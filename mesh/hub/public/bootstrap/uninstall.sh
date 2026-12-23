#!/bin/bash
# Takes the mesh off this Mac or Linux machine:   sudo bash uninstall.sh          (--dry-run only says what it would do)
# Stops the daemon and the tunnel, and removes the keys, the SSH key that was let in, the sudo rule, the firewall rules and the command.
# Left for you to decide, and said at the end: Remote Login (SSH), the power settings, and an operator account made with --full.
set -u
DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1
[ "$DRY" = 1 ] || [ "$EUID" -eq 0 ] || { echo "Run with sudo:  sudo bash $0"; exit 1; }
do_() { if [ "$DRY" = 1 ]; then echo "would run: $*"; else "$@" >/dev/null 2>&1 || true; fi; }

LUSER="${WG_INSTALL_USER:-${SUDO_USER:-$(whoami)}}"
[[ "$LUSER" =~ ^[A-Za-z_][A-Za-z0-9._-]*$ ]] || { echo "bad user name"; exit 1; }
LHOME=$(eval echo "~$LUSER")
if [ "$(uname)" = "Linux" ]; then WGDIR=/etc/wg-mesh; else WGDIR="$LHOME/.wg-mesh"; fi

# Read the key before the folder goes. Only the exact line that was added is taken out.
KEY=""
[ -f "$WGDIR/agent.json" ] && KEY="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("ssh_pubkey") or "")' "$WGDIR/agent.json" 2>/dev/null)"

if [ "$(uname)" = "Linux" ]; then
  do_ systemctl disable --now wg-mesh-agent.service
  do_ wg-quick down wgmm
  do_ rm -f /etc/systemd/system/wg-mesh-agent.service /etc/wireguard/wgmm.conf /usr/local/bin/mesh
  do_ systemctl daemon-reload
  do_ nft delete table inet onechatmesh
else
  PLIST=/Library/LaunchDaemons/com.one-chat-kit.mesh.plist
  do_ launchctl unload "$PLIST"
  do_ env PATH="/opt/homebrew/bin:/usr/local/bin:$PATH" wg-quick down "$WGDIR/wgmm.conf"
  do_ rm -f "$PLIST" /etc/pf.anchors/com.one-chat-kit.mesh.conf "$LHOME/bin/mesh"
  do_ pfctl -f /etc/pf.conf                        # back to the rules the Mac came with
fi
do_ rm -f /etc/sudoers.d/one-chat-mesh-*
AUTH="$LHOME/.ssh/authorized_keys"
if [ -n "$KEY" ] && [ -f "$AUTH" ] && [ ! -L "$AUTH" ] && grep -qxF "$KEY" "$AUTH"; then
  if [ "$DRY" = 1 ]; then echo "would remove one key from $AUTH"
  else TMP="$(mktemp)"; grep -vxF "$KEY" "$AUTH" > "$TMP" || true; cat "$TMP" > "$AUTH"; rm -f "$TMP"; fi
fi
do_ rm -rf "$WGDIR"
do_ rm -f /var/log/wg-agent.log

[ "$DRY" = 1 ] && { echo "nothing was changed"; exit 0; }
echo "The mesh is off this machine. On the admin machine, also run:  mesh remove <this device>"
if [ "$(uname)" != "Linux" ]; then
  echo "Remote Login (SSH) is still on. If you did not use it before:  sudo systemsetup -setremotelogin off"
  echo "Sleep is still switched off. To sleep normally again:          sudo pmset -a disablesleep 0; sudo pmset restoredefaults"
  echo "If you joined with --full, the extra account is still there:   System Settings > Users & Groups"
fi
