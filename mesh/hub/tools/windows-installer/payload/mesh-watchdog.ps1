# Mesh self-repair watchdog for this PC. Runs as scheduled task 'MeshWatchdog' (SYSTEM, at startup).
# Every 30 s: ping the Mac over the mesh. After repeated failures, repair in escalating steps.
$wg      = "C:\Program Files\WireGuard\wg.exe"
$conf    = "C:\wg\mesh.conf"
$log     = "C:\wg\watchdog.log"
$svc     = 'WireGuardTunnel$mesh'
$macIp   = "@@MAC_MESH_IP@@"
$macPub  = "@@MAC_PUB@@"
$macName = "@@MAC_HOST_LOCAL@@"
$fails   = 0

function Log($m) {
  if ((Test-Path $log) -and (Get-Item $log).Length -gt 1MB) { Move-Item $log "$log.old" -Force }
  Add-Content $log ("{0:yyyy-MM-dd HH:mm:ss} {1}" -f (Get-Date), $m)
}

function Ensure-Service($name) {
  $s = Get-Service $name -ErrorAction SilentlyContinue
  if ($s -and $s.Status -ne 'Running') { Log "service $name was $($s.Status): starting"; Start-Service $name -ErrorAction SilentlyContinue }
}

function Refresh-MacEndpoint {
  # The Mac's LAN address can change (router reboot / DHCP). Find it again by name and retarget the peer.
  try {
    $new = [System.Net.Dns]::GetHostAddresses($macName) | ? { $_.AddressFamily -eq 'InterNetwork' } | Select -First 1
    if (-not $new) { Log "mDNS: no address for $macName"; return }
    $cur = (& $wg show mesh endpoints) | ? { $_ -like "$macPub*" } | % { ($_ -split "`t")[1] }
    $want = "$($new.IPAddressToString):51820"
    if ($cur -ne $want) {
      Log "Mac endpoint $cur -> $want (live + mesh.conf)"
      & $wg set mesh peer $macPub endpoint $want
      $c = Get-Content $conf
      $i = 0; $out = foreach ($l in $c) { if ($l -match '^PublicKey = ' + [regex]::Escape($macPub)) { $i = 1 }
        if ($i -eq 1 -and $l -match '^Endpoint = ') { "Endpoint = $want"; $i = 0 } else { $l } }
      $out | Set-Content -Encoding ascii $conf
    } else { Log "Mac endpoint already $cur" }
  } catch { Log "Refresh-MacEndpoint error: $_" }
}

Log "watchdog start"
while ($true) {
  Ensure-Service 'sshd'
  $ok = Test-Connection -ComputerName $macIp -Count 2 -Quiet -ErrorAction SilentlyContinue
  if ($ok) {
    if ($fails -ge 2) { Log "mesh restored after $fails failed checks" }
    $fails = 0
  } else {
    $fails++
    Log "ping $macIp failed ($fails)"
    if ($fails -eq 2)  { Ensure-Service $svc }
    if ($fails -eq 4)  { Refresh-MacEndpoint }
    if ($fails -eq 6)  { Log "restarting $svc"; Restart-Service $svc -Force -ErrorAction SilentlyContinue; Start-Sleep 5; Refresh-MacEndpoint }
    if ($fails -ge 12) {
      Log "still down: full reset of $svc, retry cycle"
      Restart-Service $svc -Force -ErrorAction SilentlyContinue
      Start-Sleep 5; Refresh-MacEndpoint
      if ((Get-ScheduledTask ClaudeRemoteControl -ErrorAction SilentlyContinue).State -ne 'Running') { Log "starting ClaudeRemoteControl"; Start-ScheduledTask ClaudeRemoteControl }
      $fails = 5
    }
  }
  Start-Sleep 30
}
