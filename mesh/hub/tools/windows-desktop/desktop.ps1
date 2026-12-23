param([Parameter(Mandatory=$true)][string]$RequestPath)
$ErrorActionPreference='Stop'
$request=Get-Content -LiteralPath $RequestPath -Raw -Encoding UTF8 | ConvertFrom-Json
$resultPath=Join-Path (Split-Path $RequestPath) 'result.json'
try {
    Add-Type -AssemblyName UIAutomationClient
    Add-Type -AssemblyName UIAutomationTypes
    if ($request.action -notin @('windows','inspect','invoke','close','screenshot','key','click')) {throw 'Unsupported desktop action'}
    if ($request.process -notmatch '^[A-Za-z0-9_-]+$') {throw 'Invalid process name'}
    $ids=@(Get-Process -Name $request.process -ErrorAction SilentlyContinue | ForEach-Object {$_.Id})
    if (!$ids.Count -and $request.action -ne 'windows') {throw 'Requested application is not running'}
    $processes=@(Get-CimInstance Win32_Process)
    for($i=0;$i -lt 4;$i++) {
        $ids=@(@($ids)+@($processes | Where-Object {$_.ParentProcessId -in $ids} | ForEach-Object {$_.ProcessId}) | Sort-Object -Unique)
    }
    $root=[System.Windows.Automation.AutomationElement]::RootElement
    $windows=$root.FindAll([System.Windows.Automation.TreeScope]::Children,[System.Windows.Automation.Condition]::TrueCondition)
    $rows=@();$matches=@()
    foreach($window in $windows) {
        if ($request.action -ne 'windows' -and $window.Current.ProcessId -notin $ids) {continue}
        if($request.action -eq 'windows') {$elements=@($window)}
        else {$elements=$window.FindAll([System.Windows.Automation.TreeScope]::Subtree,[System.Windows.Automation.Condition]::TrueCondition)}
        foreach($element in $elements) {
            $current=$element.Current
            # Never collect password or edit-field values, including during inspect.
            if($current.IsPassword -or $current.ControlType.ProgrammaticName -eq 'ControlType.Edit') {continue}
            $key=($element.GetRuntimeId() -join ':')
            $patterns=@($element.GetSupportedPatterns() | ForEach-Object {$_.ProgrammaticName})
            $rows += [pscustomobject]@{key=$key;pid=$current.ProcessId;name=$current.Name;type=$current.ControlType.ProgrammaticName;automationId=$current.AutomationId;enabled=$current.IsEnabled;offscreen=$current.IsOffscreen;focusable=$current.IsKeyboardFocusable;patterns=$patterns}
            if ($request.action -in @('invoke','close','screenshot','key','click') -and $key -eq $request.control -and $current.ProcessId -eq $request.pid -and $current.Name -ceq $request.name) {$matches += $element}
            if($rows.Count -gt 500) {throw 'Application tree exceeds 500 controls; narrow the application'}
        }
    }
    if($request.action -in @('invoke','close','screenshot','key','click')) {
        if($matches.Count -ne 1) {throw 'Target is stale, ambiguous or missing; inspect again. No action performed.'}
        $target=$matches[0]
        if($target.Current.IsOffscreen -or (!$target.Current.IsEnabled -and $request.action -ne 'screenshot')) {throw 'Target is disabled or offscreen; no action performed'}
        $pattern=$null
        if($request.action -eq 'screenshot') {
            if($target.Current.ControlType.ProgrammaticName -ne 'ControlType.Window') {throw 'Screenshot requires an observed window'}
            Add-Type -AssemblyName System.Drawing
            $bounds=$target.Current.BoundingRectangle
            if($bounds.Width -lt 1 -or $bounds.Height -lt 1 -or $bounds.Width -gt 5000 -or $bounds.Height -gt 5000) {throw 'Invalid window bounds'}
            $bitmap=New-Object Drawing.Bitmap ([int]$bounds.Width),([int]$bounds.Height)
            $graphics=[Drawing.Graphics]::FromImage($bitmap)
            $png=Join-Path (Split-Path $RequestPath) 'screenshot.png'
            try {$graphics.CopyFromScreen([int]$bounds.X,[int]$bounds.Y,0,0,$bitmap.Size);$bitmap.Save($png,[Drawing.Imaging.ImageFormat]::Png)}
            finally {$graphics.Dispose();$bitmap.Dispose()}
        }
        elseif($request.action -eq 'click') {
            if($target.Current.ControlType.ProgrammaticName -ne 'ControlType.Window') {throw 'Click requires an observed window'}
            $bounds=$target.Current.BoundingRectangle
            if([int]$bounds.Width -ne $request.width -or [int]$bounds.Height -ne $request.height) {throw 'Window size changed; take a new screenshot'}
            if($request.x -lt 0 -or $request.y -lt 0 -or $request.x -ge $bounds.Width -or $request.y -ge $bounds.Height) {throw 'Click is outside the observed window'}
            Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class MeshDesktopMouse {
    [StructLayout(LayoutKind.Sequential)] public struct Point { public int X; public int Y; }
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(Point p);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr h, uint flags);
    [DllImport("user32.dll")] public static extern void mouse_event(uint flags, uint x, uint y, uint data, UIntPtr extra);
}
'@
            $shell=New-Object -ComObject WScript.Shell
            if(!$shell.AppActivate([int]$target.Current.ProcessId)) {throw 'Application could not be activated; no click sent'}
            $point=New-Object MeshDesktopMouse+Point
            $point.X=[int]$bounds.X+[int]$request.x;$point.Y=[int]$bounds.Y+[int]$request.y
            $under=[MeshDesktopMouse]::WindowFromPoint($point);[uint32]$underPid=0
            [void][MeshDesktopMouse]::GetWindowThreadProcessId($under,[ref]$underPid)
            if($underPid -notin $ids -or [MeshDesktopMouse]::GetAncestor($under,2).ToInt64() -ne $target.Current.NativeWindowHandle) {throw 'Point is covered by another window; no click sent'}
            if(![MeshDesktopMouse]::SetCursorPos($point.X,$point.Y)) {throw 'Could not position cursor; no click sent'}
            [MeshDesktopMouse]::mouse_event(2,0,0,0,[UIntPtr]::Zero)
            [MeshDesktopMouse]::mouse_event(4,0,0,0,[UIntPtr]::Zero)
        }
        elseif($request.action -eq 'key') {
            $keys=@{Enter='{ENTER}';Tab='{TAB}';Escape='{ESC}';Space=' '}
            if(!$keys.ContainsKey([string]$request.key)) {throw 'Unsupported key'}
            $shell=New-Object -ComObject WScript.Shell
            try {$target.SetFocus()}
            catch {if(!$shell.AppActivate([int]$target.Current.ProcessId)) {throw 'Application could not be activated; no key sent'}}
            $focused=[System.Windows.Automation.AutomationElement]::FocusedElement
            if($focused.Current.ProcessId -notin $ids) {throw 'Application did not gain focus; no key sent'}
            $shell.SendKeys($keys[[string]$request.key])
        }
        elseif($request.action -eq 'close') {
            if(!$target.TryGetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern,[ref]$pattern)) {throw 'Target has no native window close pattern'}
            $pattern.Close()
        }
        elseif($target.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern,[ref]$pattern)) {$pattern.Invoke()}
        elseif($target.TryGetCurrentPattern([System.Windows.Automation.LegacyIAccessiblePattern]::Pattern,[ref]$pattern)) {
            if(!$pattern.Current.DefaultAction) {throw 'Control has no default action'}
            $pattern.DoDefaultAction()
        } else {throw 'No native invocation pattern; no coordinate or keyboard fallback attempted'}
        $result=@{ok=$true;requestId=$request.id;action=$request.action;target=$request.name;verification='Run inspect and check the actual application state; invocation alone is not task completion.'}
        if($request.action -eq 'screenshot') {$result.screenshot=$png;$result.width=[int]$bounds.Width;$result.height=[int]$bounds.Height}
    } else {$result=@{ok=$true;requestId=$request.id;action=$request.action;computer=$env:COMPUTERNAME;at=(Get-Date).ToString('o');controls=$rows}}
} catch {$result=@{ok=$false;requestId=$request.id;error=$_.Exception.Message}}
$json=$result | ConvertTo-Json -Depth 6
for($i=0;$i -lt 10;$i++) {
    try {[IO.File]::WriteAllText($resultPath,$json,(New-Object Text.UTF8Encoding($false)));break}
    catch [IO.IOException] {if($i -eq 9){throw};Start-Sleep -Milliseconds 200}
}
if(!$result.ok) {exit 1}
