# FL MCP box install, FL-user-session part. Windows PowerShell 5.1 compatible.
#
# provision.ps1 runs this as an interactive scheduled task in the console session
# of the user who runs FL, because everything here is per user or per session:
# FL's Settings folder and HKCU MIDI assignment live in that profile, loopMIDI ports exist only
# while loopMIDI runs in that session, and FL must start on that desktop. It writes
# its typed result to C:\FLMCP\session\result.json, including the final fl-mcp-doctor report.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$FLExe,
    [Parameter(Mandatory)][ValidateSet('trial', 'licensed')][string]$FLLicense,
    [Parameter(Mandatory)][string]$LoopMidiExe,
    [string]$LoopMidiPortsReg
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$Root = 'C:\FLMCP'
$ResultPath = 'C:\FLMCP\session\result.json'
$BootTimeoutSeconds = 300
$steps = New-Object System.Collections.ArrayList
$doctor = $null
$sessionId = (Get-Process -Id $PID).SessionId
$scripts = Join-Path $Root 'venv\Scripts'
$python = Join-Path $scripts 'python.exe'

function Add-Step([string]$Name, [string]$Status, [string]$Detail) {
    [void]$steps.Add([ordered]@{ name = $Name; status = $Status; detail = $Detail })
}

function Invoke-Native([string]$Exe, [string[]]$Arguments) {
    # Windows PowerShell 5.1 turns native stderr into terminating errors under
    # ErrorActionPreference=Stop; the exit code is the verdict here, not stderr.
    # Output is stdout only (the JSON reports); Error keeps stderr for failure details.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = @(& $Exe @Arguments 2>&1)
        $code = $LASTEXITCODE
        $stderr = $lines | Where-Object { $_ -is [Management.Automation.ErrorRecord] }
        $stdout = $lines | Where-Object { $_ -isnot [Management.Automation.ErrorRecord] }
        return [pscustomobject]@{ Code = $code; Output = ($stdout -join "`n").Trim(); Error = ($stderr -join "`n") }
    } finally {
        $ErrorActionPreference = $previous
    }
}

try {
    if ($sessionId -eq 0) { throw 'running in session 0; this step must run in the FL user''s interactive session' }
    Add-Step 'session' 'ok' "$env:USERNAME in session $sessionId"
    # The single-session defaults: no session spool, no agent-project override.
    Remove-Item Env:FLMCP_SPOOL_ROOT, Env:FLMCP_AGENT_PROJECT -ErrorAction SilentlyContinue
    $env:FLMCP_FL_LICENSE = $FLLicense

    # FL must be closed while its MIDI assignment is edited (it rewrites it on a clean exit)
    # and before the MIDI ports change.
    Get-Process -Name FL64 -ErrorAction SilentlyContinue | Stop-Process -Force
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Process -Name FL64 -ErrorAction SilentlyContinue) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 500 }

    # --no-bridge: provision.ps1 owns the Bridge DLL (pinned by sha256), so the release download stays out.
    # --no-clients: provisioned boxes run the engine directly, with no desktop MCP client.
    $install = Invoke-Native (Join-Path $scripts 'fl-mcp-install.exe') @('--json', '--no-bridge', '--no-clients')
    $report = [pscustomobject]@{}
    if ($install.Output) { try { $report = $install.Output | ConvertFrom-Json } catch { } }
    # sound_packs and sound_search: the CC0 packs fl.sounds lists and the model and index it ranks
    # by, each checked file by file; warm runs a session's first calls and compiles stretch.
    $required = 'note_script', 'controller_script', 'sound_packs', 'sound_search', 'warm'
    foreach ($name in $required) {
        $prop = $report.PSObject.Properties[$name]
        $ok = ($null -ne $prop) -and ($prop.Value.status -eq 'OK')
        Add-Step $name $(if ($ok) { 'ok' } else { 'failed' }) $(if ($null -ne $prop) { $prop.Value.detail } else { "missing (exit $($install.Code))" })
    }
    # A written assignment is not an accepted one: only the controller hello proves it.
    $midi = $report.PSObject.Properties['midi_assignment']
    $midiFail = ($null -eq $midi) -or ($midi.Value.status -eq 'FAIL')
    Add-Step 'midi_assignment' $(if ($midiFail) { 'failed' } else { 'unverified' }) $(if ($null -ne $midi) { "$($midi.Value.status) $($midi.Value.detail)" } else { "missing (exit $($install.Code))" })
    foreach ($prop in $report.PSObject.Properties) {
        if ($prop.Name -notin ($required + 'midi_assignment') -and $prop.Value.status -eq 'FAIL') {
            Add-Step $prop.Name 'failed' $prop.Value.detail
        }
    }
    if ($install.Code -ne 0) {
        Add-Step 'fl_mcp_install' 'failed' ("fl-mcp-install exited $($install.Code)" + $(if ($install.Error) { ": $($install.Error)" } else { '' }))
    }

    # A trial FL cannot reopen a project it saved, so the agent project is reset to
    # the packaged (licensed-authored) template on every install.
    # No double quotes inside -c code: Windows PowerShell 5.1 does not escape them for native commands.
    $project = Invoke-Native $python @('-c', 'from fl_mcp.make_agent_project import create; print(create(force=True))')
    if ($project.Code -ne 0 -or -not (Test-Path -LiteralPath $project.Output)) { throw "agent project: $($project.Output) $($project.Error)" }
    Add-Step 'agent_project' 'ok' $project.Output

    if ($LoopMidiPortsReg) {
        # loopMIDI reads its ports from HKCU\Software\Tobias Erichsen\loopMIDI at start.
        $imported = Invoke-Native 'reg.exe' @('import', $LoopMidiPortsReg)
        Add-Step 'loopmidi_ports_reg' $(if ($imported.Code -eq 0) { 'ok' } else { 'failed' }) "reg import exit $($imported.Code)"
    }
    Get-Process -Name loopMIDI -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Process -FilePath $LoopMidiExe
    Start-Sleep -Seconds 5
    # The engine's own port rule (WinMM-suffixed names, exactly one match) decides.
    $ports = Invoke-Native $python @('-c', 'from fl_mcp.core.carriers.wire import windows_midi_control; windows_midi_control().close(); print(''FLMCP Req and FLMCP Res open'')')
    if ($ports.Code -eq 0) {
        Add-Step 'midi_ports' 'ok' $ports.Output
    } else {
        Add-Step 'midi_ports' 'failed' ("$($ports.Error) Create both ports once in loopMIDI in this session, then pass " +
            '`reg export "HKCU\Software\Tobias Erichsen\loopMIDI"` as -LoopMidiPortsRegUrl.')
    }

    # FL starts on the agent project so the Bridge (on the template's Master insert)
    # loads and the engine's default project path is the file FL has open.
    Start-Process -FilePath $FLExe -ArgumentList ('"' + $project.Output + '"')
    Add-Step 'fl_started' 'ok' "$FLExe `"$($project.Output)`""

    $doctorExe = Join-Path $scripts 'fl-mcp-doctor.exe'
    $deadline = (Get-Date).AddSeconds($BootTimeoutSeconds)
    do {
        Start-Sleep -Seconds 10
        $run = Invoke-Native $doctorExe @()
        try { $doctor = $run.Output | ConvertFrom-Json } catch { $doctor = $null }
    } while (($null -eq $doctor -or $doctor.status -ne 'ok') -and (Get-Date) -lt $deadline)
    if ($null -eq $doctor) {
        Add-Step 'doctor' 'failed' "fl-mcp-doctor printed no report (exit $($run.Code))"
    } elseif ($doctor.status -eq 'ok') {
        Add-Step 'doctor' 'ok' 'control plane, note plane, and project file connected'
    } else {
        $notConnected = foreach ($plane in 'control_plane', 'note_plane', 'project_file') {
            if (-not $doctor.$plane.connected) { "${plane}: $($doctor.$plane.detail)" }
        }
        Add-Step 'doctor' 'failed' ("not ready after $BootTimeoutSeconds s: " + ($notConnected -join '; '))
    }
} catch {
    Add-Step 'unexpected' 'failed' $_.Exception.Message
}

$result = [ordered]@{ session_id = $sessionId; steps = $steps; doctor = $doctor }
[IO.File]::WriteAllText($ResultPath, ($result | ConvertTo-Json -Depth 12), (New-Object System.Text.UTF8Encoding $false))
