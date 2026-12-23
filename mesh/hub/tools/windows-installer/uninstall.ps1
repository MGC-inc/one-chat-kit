# Takes the mesh off this Windows PC. Run in an ADMINISTRATOR PowerShell. ASCII only on purpose.
# WireGuard itself, OpenSSH and Claude Code stay installed.
$ErrorActionPreference = 'Continue'
foreach ($t in 'MeshWatchdog', 'ClaudeRemoteControl') {
  Stop-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
  Unregister-ScheduledTask -TaskName $t -Confirm:$false -ErrorAction SilentlyContinue
}
if (Test-Path 'C:\Program Files\WireGuard\wireguard.exe') { & 'C:\Program Files\WireGuard\wireguard.exe' /uninstalltunnelservice mesh }
Remove-NetFirewallRule -Name 'SSH-from-mesh' -ErrorAction SilentlyContinue
Stop-Service sshd -ErrorAction SilentlyContinue
Set-Service sshd -StartupType Disabled -ErrorAction SilentlyContinue
powercfg /restoredefaultschemes
Remove-Item -Recurse -Force C:\wg, "$env:USERPROFILE\wg\desktop-control" -ErrorAction SilentlyContinue
Write-Host 'Done. SSH is stopped. One line is left for you: open C:\ProgramData\ssh\administrators_authorized_keys and delete the key of the Mac.'
Write-Host 'On the Mac:  mesh remove <this PC>'
