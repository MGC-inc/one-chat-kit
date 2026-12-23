# Always-on Claude Remote Control, run by scheduled task 'ClaudeRemoteControl'.
$claude = "@@CLAUDE_PATH@@"
$log = "C:\wg\claude-rc.log"
while ($true) {
  Add-Content $log ("=== start " + (Get-Date))
  try {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $claude
    $psi.Arguments = "rc --name @@NAME@@"
    $psi.WorkingDirectory = "C:\wg\workspace"
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $p = [System.Diagnostics.Process]::Start($psi)
    Add-Content $log ("pid " + $p.Id)
    # answer the one-time "Enable Remote Control?" prompt; keep stdin open afterwards
    $p.StandardInput.WriteLine("y"); $p.StandardInput.Flush()
    $o = $p.StandardOutput.ReadToEndAsync(); $e = $p.StandardError.ReadToEndAsync()
    $p.WaitForExit()
    Add-Content $log ("exit code " + $p.ExitCode)
    Add-Content $log ($o.Result.Substring(0, [Math]::Min(2000, $o.Result.Length)))
    Add-Content $log ($e.Result.Substring(0, [Math]::Min(2000, $e.Result.Length)))
  } catch { Add-Content $log ("error: " + $_) }
  Add-Content $log ("=== exit " + (Get-Date))
  Start-Sleep 15
}
