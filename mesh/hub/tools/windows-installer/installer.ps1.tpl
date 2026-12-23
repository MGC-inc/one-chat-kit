# Mesh installer for Windows: @@NAME@@  (mesh IP @@MESH_IP@@)
# Served once by `mesh windows @@NAME@@` from the admin Mac. ASCII only on purpose (Japanese Windows).
# Generates this PC's WireGuard key HERE (no private key ever travels), registers only the public key,
# then sets up: WireGuard tunnel service, SSH (mesh only), no-sleep power settings,
# always-on Claude remote session, and a self-repair watchdog.
# Set $env:MESH_DRYRUN = 1 before running to print the steps without changing anything.
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$dry = [bool]$env:MESH_DRYRUN
$NAME = '@@NAME@@'; $MESHIP = '@@MESH_IP@@'; $WGPORT = @@WG_PORT@@
$MACPUB = '@@MAC_PUB@@'; $MACEP = '@@MAC_LAN_ENDPOINT@@'; $MACIP = '@@MAC_MESH_IP@@'; $MACHOST = '@@MAC_HOST_LOCAL@@'
$SSHKEY = '@@SSH_PUBKEY@@'
$BASE = '@@BASE@@'
$WG = 'C:\Program Files\WireGuard'
$results = [ordered]@{}

function Step($n, [scriptblock]$body) {
  Write-Host ("== " + $n) -ForegroundColor Cyan
  if ($dry) { Write-Host "   (dry run: skipped)"; $results[$n] = 'dry-run'; return }
  try { & $body; $results[$n] = 'ok' } catch { Write-Warning ("$n failed: $_"); $results[$n] = "FAILED: $_" }
}

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin -and -not $dry) { Write-Host "Run this from an ADMINISTRATOR PowerShell (right-click Start > Terminal (Admin))." -ForegroundColor Red; return }
New-Item -ItemType Directory -Force C:\wg | Out-Null

function Decode($b64) { [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64)) }

Step '1. WireGuard installed' {
  if (-not (Test-Path "$WG\wg.exe")) {
    $done = $false
    if (Get-Command winget -ErrorAction SilentlyContinue) { winget install --id WireGuard.WireGuard -e --silent --accept-package-agreements --accept-source-agreements | Out-Null; $done = Test-Path "$WG\wg.exe" }
    if (-not $done) {
      $msi = "$env:TEMP\wireguard.msi"
      Invoke-WebRequest 'https://download.wireguard.com/windows-client/wireguard-amd64-0.5.3.msi' -OutFile $msi -UseBasicParsing
      $sig = Get-AuthenticodeSignature $msi
      if ($sig.Status -ne 'Valid') { throw "WireGuard MSI signature invalid: $($sig.Status)" }
      Start-Process msiexec.exe -ArgumentList "/i `"$msi`" /qn" -Wait
    }
  }
  if (-not (Test-Path "$WG\wg.exe")) { throw 'WireGuard install failed' }
}

Step '2. Key generated on this PC and public key registered' {
  $kf = 'C:\wg\priv.key'
  if (-not (Test-Path $kf)) { (& "$WG\wg.exe" genkey).Trim() | Set-Content -Encoding ascii $kf }
  icacls C:\wg /inheritance:r /grant 'SYSTEM:(OI)(CI)F' /grant 'Administrators:(OI)(CI)F' /grant 'Users:(OI)(CI)RX' | Out-Null
  icacls $kf /inheritance:r /grant 'SYSTEM:F' /grant 'Administrators:F' | Out-Null
  $pub = ((Get-Content $kf).Trim() | & "$WG\wg.exe" pubkey).Trim()
  $h = New-Object Security.Cryptography.HMACSHA256
  $h.Key = [Text.Encoding]::ASCII.GetBytes([string]$env:MESH_CODE)
  $proof = [BitConverter]::ToString($h.ComputeHash([Text.Encoding]::ASCII.GetBytes($pub))).Replace('-', '').ToLower()
  $body = @{ pubkey = $pub; host = $env:COMPUTERNAME; proof = $proof } | ConvertTo-Json
  $r = Invoke-RestMethod -Uri "$BASE/register" -Method Post -Body $body -ContentType 'application/json'
  if (-not $r.ok) { throw "register refused: $($r.error)" }
  Write-Host "   registered public key $pub"
}

Step '3. Tunnel config + service (starts at boot)' {
  $k = (Get-Content C:\wg\priv.key).Trim()
  @"
[Interface]
PrivateKey = $k
Address = $MESHIP/32
MTU = 1280

@@HUB_PEER@@
[Peer]
PublicKey = $MACPUB
Endpoint = $MACEP
AllowedIPs = $MACIP/32
PersistentKeepalive = 25
"@ | Set-Content -Encoding ascii C:\wg\mesh.conf
  icacls C:\wg\mesh.conf /inheritance:r /grant 'SYSTEM:F' /grant 'Administrators:F' | Out-Null
  $k = $null
  if (Get-Service 'WireGuardTunnel$mesh' -ErrorAction SilentlyContinue) { & "$WG\wireguard.exe" /uninstalltunnelservice mesh; Start-Sleep 3 }
  & "$WG\wireguard.exe" /installtunnelservice C:\wg\mesh.conf
  Start-Sleep 12
  if (-not (Test-Connection $MACIP -Count 2 -Quiet)) { Write-Warning "   cannot reach $MACIP yet (the Mac may need a few more seconds to learn this PC)" }
}

Step '4. SSH server (mesh only) + admin Mac key' {
  if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {
    $job = Start-Job { Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0 }
    if (-not (Wait-Job $job -Timeout 120)) {
      Stop-Job $job; Remove-Job $job -Force
      Write-Host '   Windows Update is slow: using the official Microsoft MSI instead'
      $rel = Invoke-RestMethod 'https://api.github.com/repos/PowerShell/Win32-OpenSSH/releases/latest' -Headers @{ 'User-Agent' = 'mesh-installer' }
      $asset = $rel.assets | ? { $_.name -match 'OpenSSH-Win64.*\.msi$' } | Select -First 1
      $msi = "$env:TEMP\$($asset.name)"
      Invoke-WebRequest $asset.browser_download_url -OutFile $msi -UseBasicParsing
      $sig = Get-AuthenticodeSignature $msi
      if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'Microsoft') { throw "OpenSSH MSI signature check failed" }
      Start-Process msiexec.exe -ArgumentList "/i `"$msi`" /qn" -Wait
    }
  }
  Set-Service sshd -StartupType Automatic -ErrorAction SilentlyContinue
  if ((Get-Service sshd).StartType -ne 'Automatic') { Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\sshd' -Name Start -Value 2 }
  Start-Service sshd -ErrorAction SilentlyContinue
  # only the mesh may reach port 22: disable every stock allow-from-anywhere rule
  Get-NetFirewallRule -Direction Inbound -Enabled True -ErrorAction SilentlyContinue | ? { ($_ | Get-NetFirewallPortFilter).LocalPort -eq '22' -and $_.DisplayName -ne 'SSH from mesh only' } | Disable-NetFirewallRule
  if (-not (Get-NetFirewallRule -Name 'SSH-from-mesh' -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -Name 'SSH-from-mesh' -DisplayName 'SSH from mesh only' -Direction Inbound -Protocol TCP -LocalPort 22 -RemoteAddress @@MESH_NET@@ -Action Allow -Profile Any | Out-Null
  }
  $ak = 'C:\ProgramData\ssh\administrators_authorized_keys'
  if (-not (Test-Path $ak) -or -not (Select-String -Path $ak -SimpleMatch $SSHKEY -Quiet)) { Add-Content -Path $ak -Value $SSHKEY -Encoding ascii }
  icacls $ak /inheritance:r /grant 'SYSTEM:F' /grant 'Administrators:F' | Out-Null
}

Step '5. Never sleep / no screensaver / no auto-lock' {
  powercfg /change standby-timeout-ac 0;  powercfg /change standby-timeout-dc 0
  powercfg /change monitor-timeout-ac 0;  powercfg /change monitor-timeout-dc 0
  powercfg /change hibernate-timeout-ac 0; powercfg /change hibernate-timeout-dc 0
  powercfg /change disk-timeout-ac 0;     powercfg /change disk-timeout-dc 0
  powercfg /hibernate off
  powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
  powercfg /setdcvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
  powercfg /setacvalueindex SCHEME_CURRENT SUB_NONE CONSOLELOCK 0
  powercfg /setdcvalueindex SCHEME_CURRENT SUB_NONE CONSOLELOCK 0
  powercfg /setactive SCHEME_CURRENT
  $d = 'HKCU:\Control Panel\Desktop'
  Set-ItemProperty $d ScreenSaveActive 0; Set-ItemProperty $d ScreenSaverIsSecure 0
  Remove-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -Name InactivityTimeoutSecs -ErrorAction SilentlyContinue
  Get-NetAdapter -Physical | % { try { Set-NetAdapterPowerManagement -Name $_.Name -AllowComputerToTurnOffDevice Disabled -ErrorAction Stop } catch {} }
}

Step '6. Mesh self-repair watchdog' {
  Decode '@@WATCHDOG_B64@@' | Set-Content -Encoding ascii C:\wg\mesh-watchdog.ps1
  $a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\wg\mesh-watchdog.ps1'
  $t = New-ScheduledTaskTrigger -AtStartup
  $s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
  Register-ScheduledTask -TaskName 'MeshWatchdog' -Action $a -Trigger $t -Settings $s -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
  Start-ScheduledTask -TaskName 'MeshWatchdog'
}

Step '7. Always-on Claude remote session (backup route)' {
  $claude = (Get-Command claude -ErrorAction SilentlyContinue).Source
  if (-not $claude -and (Test-Path "$env:USERPROFILE\.local\bin\claude.exe")) { $claude = "$env:USERPROFILE\.local\bin\claude.exe" }
  if (-not $claude) { Write-Warning '   Claude Code is not installed on this PC: skipping (install it, then re-run this installer)'; $results['7. Always-on Claude remote session (backup route)'] = 'skipped (claude not installed)'; return }
  New-Item -ItemType Directory -Force C:\wg\workspace | Out-Null
  # claude rc refuses the home folder; it needs a trusted project folder. Trust only this empty one.
  $cj = "$env:USERPROFILE\.claude.json"
  if (Test-Path $cj) {
    Copy-Item $cj "$cj.bak-before-mesh-installer" -Force
    $j = Get-Content $cj -Raw | ConvertFrom-Json
    $key = 'C:/wg/workspace'
    if (-not $j.projects) { $j | Add-Member -NotePropertyName projects -NotePropertyValue ([pscustomobject]@{}) }
    if (-not $j.projects.PSObject.Properties[$key]) { $j.projects | Add-Member -NotePropertyName $key -NotePropertyValue ([pscustomobject]@{ hasTrustDialogAccepted = $true; allowedTools = @() }) }
    else { $j.projects.$key.hasTrustDialogAccepted = $true }
    $j | ConvertTo-Json -Depth 100 | Set-Content -Encoding utf8 $cj
  } else { Write-Warning '   no .claude.json yet: run `claude` once as this user, sign in, then re-run this installer' }
  (Decode '@@CLAUDERC_B64@@').Replace('@@CLAUDE_PATH@@', $claude) | Set-Content -Encoding ascii C:\wg\claude-rc.ps1
  $a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\wg\claude-rc.ps1'
  $t = New-ScheduledTaskTrigger -AtLogOn
  $s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
  Register-ScheduledTask -TaskName 'ClaudeRemoteControl' -Action $a -Trigger $t -Settings $s -User $env:USERNAME -RunLevel Limited -Force | Out-Null
  Start-ScheduledTask -TaskName 'ClaudeRemoteControl'
}

Write-Host ''
Write-Host '== Summary' -ForegroundColor Cyan
$results.GetEnumerator() | % { Write-Host ("  {0,-60} {1}" -f $_.Key, $_.Value) }
if (-not $dry) {
  try { Invoke-RestMethod -Uri "$BASE/done" -Method Post -ContentType 'application/json' -Body (@{ host = $env:COMPUTERNAME; user = $env:USERNAME; results = $results } | ConvertTo-Json) | Out-Null } catch {}
}
Write-Host ''
Write-Host "Done. From the Mac:  mesh ssh $NAME" -ForegroundColor Green
