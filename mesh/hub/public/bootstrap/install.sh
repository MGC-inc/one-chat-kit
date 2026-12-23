#!/bin/bash
# mesh agent installer for a Mac — run ONCE with sudo:   sudo bash install.sh
# Installs the wg-agent as a root LaunchDaemon, which brings WireGuard up,
# registers this node with the broker, and keeps the P2P link alive.
set -e
[ "$EUID" -eq 0 ] || { echo "Run with sudo:  sudo bash $0"; exit 1; }
LUSER="${WG_INSTALL_USER:-${SUDO_USER:-$(logname)}}"
[[ "$LUSER" =~ ^[A-Za-z_][A-Za-z0-9._-]*$ ]] || { echo "bad user name: $LUSER"; exit 1; }
LHOME=$(eval echo "~$LUSER")
WGDIR="$LHOME/.wg-mesh"
for f in agent.json wgmm.conf wg-agent.py priv.key; do
  [ -f "$WGDIR/$f" ] || { echo "missing $WGDIR/$f — set up config first"; exit 1; }
done
chmod 700 "$WGDIR"; chmod 600 "$WGDIR/agent.json" "$WGDIR/wgmm.conf" "$WGDIR/priv.key"
PY=$(command -v python3 || echo /usr/bin/python3)
PLIST=/Library/LaunchDaemons/com.one-chat-kit.mesh.plist
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.one-chat-kit.mesh</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>$WGDIR/wg-agent.py</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>WG_AGENT_CONF</key><string>$WGDIR/agent.json</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>SoftResourceLimits</key><dict>
    <key>NumberOfFiles</key><integer>4096</integer>
  </dict>
  <key>HardResourceLimits</key><dict>
    <key>NumberOfFiles</key><integer>8192</integer>
  </dict>
  <key>StandardOutPath</key><string>/var/log/wg-agent.log</string>
  <key>StandardErrorPath</key><string>/var/log/wg-agent.log</string>
</dict></plist>
PL
chown root:wheel "$PLIST"
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "✅ wg-agent installed + loaded. Bringing the link up…"
sleep 6
tail -8 /var/log/wg-agent.log 2>/dev/null || true
echo "--- now check from a normal shell:  ~/bin/mesh status ---"
