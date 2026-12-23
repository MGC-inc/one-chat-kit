#!/usr/bin/env python3
"""Native Windows UI Automation over the existing mesh SSH transport."""
import argparse
import base64
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid


def load_mesh():
    source = Path(__file__).resolve().parents[2] / 'public/bootstrap/mesh'
    loader = importlib.machinery.SourceFileLoader('mesh_desktop_transport', str(source))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def ps(ssh, script, timeout=55):
    prefix = "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';[Console]::OutputEncoding=New-Object Text.UTF8Encoding($false);"
    encoded = base64.b64encode((prefix + script).encode('utf-16le')).decode()
    return subprocess.run([*ssh, 'powershell -NoProfile -NonInteractive -EncodedCommand ' + encoded],
                          capture_output=True, timeout=timeout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('device')
    parser.add_argument('action', choices=['install', 'windows', 'inspect', 'invoke', 'close', 'screenshot', 'key', 'click'])
    parser.add_argument('--process', default='explorer')
    parser.add_argument('--control')
    parser.add_argument('--pid', type=int)
    parser.add_argument('--name')
    parser.add_argument('--output')
    parser.add_argument('--key', choices=['Enter','Tab','Escape','Space'])
    parser.add_argument('--x', type=int)
    parser.add_argument('--y', type=int)
    parser.add_argument('--width', type=int)
    parser.add_argument('--height', type=int)
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', args.device) or not re.fullmatch(r'[A-Za-z0-9_-]+', args.process):
        parser.error('Invalid device or process name')
    if args.action in ('invoke','close','screenshot','key','click') and not (args.control and args.pid and args.name is not None):
        parser.error('This action requires --control, --pid and --name from a fresh inspect result')
    if args.action == 'screenshot' and not args.output:
        parser.error('screenshot requires --output FILE.png')
    if args.action == 'key' and not args.key:
        parser.error('key requires --key')
    if args.action == 'click' and any(v is None for v in (args.x,args.y,args.width,args.height)):
        parser.error('click requires --x/--y and --width/--height from a fresh window screenshot')
    mesh = load_mesh()
    device = (mesh.CONF.get('static_devices') or {}).get(args.device, {})
    if device.get('os') != 'windows':
        parser.error('Device must be a registered Windows mesh host')
    target, ssh, route = mesh._ssh_command_args(args.device)
    if not target:
        parser.error('Unknown SSH target')
    print('Desktop transport: ' + route, file=sys.stderr)
    # Stable owner-controlled directory. All paths are obtained from the target, never guessed.
    probe = ps(ssh, "[pscustomobject]@{root=(Join-Path $env:USERPROFILE 'wg\\desktop-control');user=([Security.Principal.WindowsIdentity]::GetCurrent().Name)}|ConvertTo-Json -Compress")
    if probe.returncode:
        sys.stderr.write(probe.stderr.decode('utf-8', errors='replace'))
        return probe.returncode
    host = json.loads(probe.stdout.decode('utf-8-sig'))
    root = host['root']
    if not re.fullmatch(r'[A-Za-z]:\\[A-Za-z0-9_ .\\-]+', root):
        raise ValueError('Unsupported remote home path')
    target_scp, scp, scp_route = mesh._scp_args(args.device)
    # Pin this invocation to one transport; never resend an action after loss of connection.
    if target_scp != mesh._format_scp_target(target) or scp_route != route:
        raise RuntimeError('Transport changed during setup; retry inspection before invoking')
    if args.action == 'install':
        created = ps(ssh, "New-Item -ItemType Directory -Force -Path '" + root + "'|Out-Null")
        if created.returncode:
            sys.stderr.write(created.stderr.decode('utf-8', errors='replace'))
            return created.returncode
        dest = root.replace('\\', '/') + '/desktop.ps1'
        subprocess.run([*scp, str(Path(__file__).with_name('desktop.ps1')), target_scp + ':' + dest], check=True, timeout=30)
        checked = ps(ssh, "$t=$null;$e=$null;[Management.Automation.Language.Parser]::ParseFile('" + root + "\\desktop.ps1',[ref]$t,[ref]$e)|Out-Null;if($e.Count){throw ($e|Out-String)};'Native desktop worker installed; no listener, startup task or credential created.'")
        sys.stdout.write(checked.stdout.decode('utf-8-sig', errors='replace'))
        sys.stderr.write(checked.stderr.decode('utf-8', errors='replace'))
        return checked.returncode
    request_id = uuid.uuid4().hex
    job = root + '\\' + request_id
    prepared = ps(ssh, "if(!(Test-Path '"+root+"\\desktop.ps1')){throw 'Run mesh desktop DEVICE install first'};New-Item -ItemType Directory -Path '"+job+"'|Out-Null")
    if prepared.returncode:
        sys.stderr.write(prepared.stderr.decode('utf-8', errors='replace'))
        return prepared.returncode
    request = {'id': request_id, 'action': args.action, 'process': args.process,
               'control': args.control, 'pid': args.pid, 'name': args.name, 'key': args.key,
               'x': args.x, 'y': args.y, 'width': args.width, 'height': args.height}
    with tempfile.TemporaryDirectory(prefix='mesh-desktop-') as temp:
        path = Path(temp) / 'request.json'
        path.write_text(json.dumps(request, ensure_ascii=False), encoding='utf-8')
        subprocess.run([*scp, str(path), target_scp + ':' + job.replace('\\', '/') + '/request.json'], check=True, timeout=30)
    task = 'MeshDesktop-' + request_id
    script = r'''
$root='ROOT';$job='JOB';$name='TASK'
$principal=New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Highest
$settings=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 1)
$action=New-ScheduledTaskAction -Execute powershell.exe -Argument ('-NoProfile -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "'+$root+'\desktop.ps1" -RequestPath "'+$job+'\request.json"')
Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Settings $settings|Out-Null
try {
 Start-ScheduledTask $name
 $deadline=(Get-Date).AddSeconds(40)
 while(!(Test-Path ($job+'\result.json')) -and (Get-Date) -lt $deadline){Start-Sleep -Milliseconds 300}
 if(!(Test-Path ($job+'\result.json'))){throw 'Desktop outcome unknown; task timed out. Do not retry an invocation without inspecting.'}
 $result=Get-Content ($job+'\result.json') -Raw -Encoding UTF8 | ConvertFrom-Json
 $result | ConvertTo-Json -Depth 6
 if(!$result.ok){exit 1}
} finally {Unregister-ScheduledTask $name -Confirm:$false -ErrorAction SilentlyContinue}
'''.replace('ROOT', root).replace('JOB', job).replace('TASK', task)
    try:
        result = ps(ssh, script)
    except subprocess.TimeoutExpired:
        print('Desktop outcome unknown: SSH timed out. Inspect before any retry.', file=sys.stderr)
        return 3
    sys.stdout.write(result.stdout.decode('utf-8-sig', errors='replace'))
    sys.stderr.write(result.stderr.decode('utf-8', errors='replace'))
    if result.returncode == 255:
        print('Desktop outcome unknown: connection lost. No retry performed.', file=sys.stderr)
        return 3
    if result.returncode == 0 and args.action == 'screenshot':
        data = json.loads(result.stdout.decode('utf-8-sig'))
        expected = job + '\\screenshot.png'
        if data.get('screenshot') != expected:
            raise ValueError('Unexpected screenshot path')
        subprocess.run([*scp, target_scp + ':' + expected.replace('\\', '/'), args.output], check=True, timeout=30)
    return result.returncode


if __name__ == '__main__':
    sys.exit(main())
