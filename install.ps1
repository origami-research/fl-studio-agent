# One-command Windows setup for FL Studio Agent (Windows PowerShell 5.1 and PowerShell 7):
#   irm https://raw.githubusercontent.com/origami-research/fl-studio-agent/main/install.ps1 | iex
#
# Elevates to Administrator under the current user if needed, checks that FL Studio is
# closed, ensures uv and loopMIDI (SHA-256 verified) are installed, adds the FLMCP Req
# and FLMCP Res virtual MIDI ports without disturbing existing ports, enables loopMIDI
# autostart, and runs fl-mcp-install. Safe to rerun. -Package installs a wheel file instead of the newest release.
[CmdletBinding(PositionalBinding = $false)]
param(
    [switch]$NoElevate,
    [switch]$StopFL,
    [string]$Package = 'fl-studio-agent@latest',
    [string]$InitiatingUser = '',
    [string]$LogPath = '',
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$RemainingArgs = @()
)

$flmcpBootstrap = {
    [CmdletBinding(PositionalBinding = $false)]
    param(
        [switch]$NoElevate,
        [switch]$StopFL,
        [string]$Package = 'fl-studio-agent@latest',
        [string]$InitiatingUser = '',
        [string]$LogPath = '',
        [Parameter(ValueFromRemainingArguments = $true)]
        [string[]]$RemainingArgs = @()
    )

    $ErrorActionPreference = 'Stop'
    Set-StrictMode -Version Latest

    $InstallScriptUrl = 'https://raw.githubusercontent.com/origami-research/fl-studio-agent/main/install.ps1'
    $MacInstallCommand = 'curl -fsSL https://raw.githubusercontent.com/origami-research/fl-studio-agent/main/install.sh | sh'
    $UvInstallUrl = 'https://astral.sh/uv/install.ps1'
    # Pinned to the TobiasErichsen.loopMIDI 1.0.16.27 release archive (same pin as scripts/windows/provision.ps1).
    $LoopMidiZipUrl = 'https://www.tobias-erichsen.de/wp-content/uploads/2020/01/loopMIDISetup_1_0_16_27.zip'
    $LoopMidiZipSha256 = '975399EB76E2C5A1D553ECD8975AB361261CCAB8FD9412B8060B19877CB4E0D5'
    $LoopMidiRegKey = 'HKCU:\Software\Tobias Erichsen\loopMIDI'
    $LoopMidiPortsKey = 'HKCU:\Software\Tobias Erichsen\loopMIDI\Ports'
    $RunRegKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    $RequiredPorts = @('FLMCP Req', 'FLMCP Res')
    $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

    function Write-Notice([string]$Message) {
        Write-Host $Message
        if ($LogPath) {
            [IO.File]::AppendAllText($LogPath, $Message + [Environment]::NewLine, $Utf8NoBom)
        }
    }

    function Format-Win32Arg([string]$Value) {
        if ($null -eq $Value -or $Value.Length -eq 0) {
            return '""'
        }
        if ($Value -notmatch '[\s"]') {
            return $Value
        }
        $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
        $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
        return '"' + $escaped + '"'
    }

    function Test-IsAdministrator {
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object Security.Principal.WindowsPrincipal($identity)
        return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    }

    function Test-InteractiveSession {
        if (-not [Environment]::UserInteractive) {
            return $false
        }
        try {
            return ((Get-Process -Id $PID).SessionId -ne 0)
        } catch {
            return $true
        }
    }

    function Find-Uvx {
        foreach ($name in @('uvx.exe', 'uvx')) {
            $cmd = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($null -ne $cmd) {
                if ($cmd.Path) { return $cmd.Path }
                if ($cmd.Source) { return $cmd.Source }
            }
        }
        $candidates = @()
        if ($env:USERPROFILE) {
            $candidates += (Join-Path $env:USERPROFILE '.local\bin')
            $candidates += (Join-Path $env:USERPROFILE '.cargo\bin')
        }
        foreach ($dir in $candidates) {
            $exe = Join-Path $dir 'uvx.exe'
            if (Test-Path -LiteralPath $exe) {
                $entries = @($env:PATH -split ';' | Where-Object { $_ })
                if ($entries -notcontains $dir) {
                    $env:PATH = "$dir;$env:PATH"
                }
                return $exe
            }
        }
        return $null
    }

    function Find-LoopMidi {
        $bases = @(${env:ProgramFiles(x86)}, $env:ProgramFiles)
        foreach ($base in $bases) {
            if (-not $base) { continue }
            $candidate = Join-Path $base 'Tobias Erichsen\loopMIDI\loopMIDI.exe'
            if (Test-Path -LiteralPath $candidate) {
                return $candidate
            }
        }
        return $null
    }

    function Ensure-FLClosed {
        $running = @(Get-Process -Name 'FL64' -ErrorAction SilentlyContinue)
        if ($running.Count -eq 0) {
            return
        }
        if (-not $StopFL) {
            throw 'FL Studio (FL64.exe) is currently running. Close FL Studio first so its MIDI registry settings and Bridge plugin are not locked, then rerun (or pass -StopFL).'
        }
        Write-Notice "Stopping FL Studio ($($running.Count) FL64.exe process(es))..."
        foreach ($proc in $running) {
            Stop-Process -Id $proc.Id -Force
        }
        $deadline = (Get-Date).AddSeconds(30)
        while (@(Get-Process -Name 'FL64' -ErrorAction SilentlyContinue).Count -gt 0 -and (Get-Date) -lt $deadline) {
            Start-Sleep -Milliseconds 500
        }
        if (@(Get-Process -Name 'FL64' -ErrorAction SilentlyContinue).Count -gt 0) {
            throw 'FL64.exe is still running after 30 seconds. Close FL Studio manually and rerun.'
        }
    }

    function Ensure-Uvx {
        $uvx = Find-Uvx
        if ($uvx) {
            return $uvx
        }
        Write-Notice 'Installing uv...'
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        Invoke-RestMethod -Uri $UvInstallUrl | Invoke-Expression | Out-Host
        if ($env:USERPROFILE) {
            foreach ($dir in @((Join-Path $env:USERPROFILE '.cargo\bin'), (Join-Path $env:USERPROFILE '.local\bin'))) {
                if (Test-Path -LiteralPath $dir) {
                    $entries = @($env:PATH -split ';' | Where-Object { $_ })
                    if ($entries -notcontains $dir) {
                        $env:PATH = "$dir;$env:PATH"
                    }
                }
            }
        }
        $uvx = Find-Uvx
        if (-not $uvx) {
            throw "uv installed, but uvx.exe was not found on PATH or under $env:USERPROFILE\.local\bin."
        }
        return $uvx
    }

    function Install-LoopMidi {
        $loopMidi = Find-LoopMidi
        if ($loopMidi) {
            return $loopMidi
        }
        Write-Notice 'Installing loopMIDI (virtual MIDI ports for Windows)...'
        $tempDir = Join-Path ([IO.Path]::GetTempPath()) ("flmcp-loopmidi-{0}" -f [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Force -Path $tempDir | Out-Null
        try {
            $zipPath = Join-Path $tempDir 'loopMIDISetup_1_0_16_27.zip'
            $extractDir = Join-Path $tempDir 'extracted'
            [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
            (New-Object System.Net.WebClient).DownloadFile($LoopMidiZipUrl, $zipPath)
            $actualHash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToUpperInvariant()
            if ($actualHash -ne $LoopMidiZipSha256.ToUpperInvariant()) {
                throw "loopMIDI archive SHA-256 mismatch (got $actualHash, expected $LoopMidiZipSha256)."
            }
            Expand-Archive -LiteralPath $zipPath -DestinationPath $extractDir -Force
            $installer = Join-Path $extractDir 'loopMIDISetup.exe'
            if (-not (Test-Path -LiteralPath $installer)) {
                throw 'loopMIDI archive did not contain loopMIDISetup.exe.'
            }
            $proc = Start-Process -FilePath $installer -ArgumentList '/quiet', '/norestart' -Wait -PassThru
            if ($proc.ExitCode -notin @(0, 3010)) {
                throw "loopMIDI installer exited with code $($proc.ExitCode)."
            }
        } finally {
            Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
        }
        $loopMidi = Find-LoopMidi
        if (-not $loopMidi) {
            throw 'loopMIDI installer finished, but loopMIDI.exe was not found under Program Files.'
        }
        return $loopMidi
    }

    function Configure-LoopMidi([string]$LoopMidiExe) {
        if (-not (Test-Path -LiteralPath $LoopMidiRegKey)) {
            New-Item -Path $LoopMidiRegKey -Force | Out-Null
        }
        $defaults = @(
            @{ Name = 'SysexSize'; Value = 256 },
            @{ Name = 'DetectFeedback'; Value = 1 },
            @{ Name = 'CommandTreshhold'; Value = 5000 },
            @{ Name = 'TreshholdDuration'; Value = 5 }
        )
        $existingSettings = Get-ItemProperty -LiteralPath $LoopMidiRegKey -ErrorAction SilentlyContinue
        foreach ($item in $defaults) {
            $prop = if ($null -ne $existingSettings) { $existingSettings.PSObject.Properties[$item.Name] } else { $null }
            if ($null -eq $prop) {
                New-ItemProperty -LiteralPath $LoopMidiRegKey -Name $item.Name -PropertyType DWord -Value $item.Value -Force | Out-Null
            }
        }

        if (-not (Test-Path -LiteralPath $LoopMidiPortsKey)) {
            New-Item -Path $LoopMidiPortsKey -Force | Out-Null
        }
        # Non-destructive: add FLMCP Req and FLMCP Res without touching any other ports in HKCU\...\Ports.
        $existingPorts = Get-ItemProperty -LiteralPath $LoopMidiPortsKey -ErrorAction SilentlyContinue
        $portsAdded = $false
        foreach ($portName in $RequiredPorts) {
            $prop = if ($null -ne $existingPorts) { $existingPorts.PSObject.Properties[$portName] } else { $null }
            if ($null -eq $prop -or [int]$prop.Value -ne 1) {
                New-ItemProperty -LiteralPath $LoopMidiPortsKey -Name $portName -PropertyType DWord -Value 1 -Force | Out-Null
                $portsAdded = $true
            }
        }

        if (-not (Test-Path -LiteralPath $RunRegKey)) {
            New-Item -Path $RunRegKey -Force | Out-Null
        }
        $existingRun = Get-ItemProperty -LiteralPath $RunRegKey -ErrorAction SilentlyContinue
        $runProp = if ($null -ne $existingRun) { $existingRun.PSObject.Properties['loopMIDI'] } else { $null }
        if ($null -eq $runProp -or [string]::IsNullOrWhiteSpace([string]$runProp.Value)) {
            New-ItemProperty -LiteralPath $RunRegKey -Name 'loopMIDI' -PropertyType String -Value ('"{0}"' -f $LoopMidiExe) -Force | Out-Null
        }

        # loopMIDI reads HKCU\Software\Tobias Erichsen\loopMIDI\Ports only at startup.
        $running = @(Get-Process -Name 'loopMIDI' -ErrorAction SilentlyContinue)
        if ($running.Count -eq 0 -or $portsAdded) {
            if ($running.Count -gt 0) {
                Write-Notice 'Restarting loopMIDI so newly configured FLMCP ports come online...'
                foreach ($proc in $running) {
                    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
                }
                $stopDeadline = (Get-Date).AddSeconds(5)
                while (@(Get-Process -Name 'loopMIDI' -ErrorAction SilentlyContinue).Count -gt 0 -and (Get-Date) -lt $stopDeadline) {
                    Start-Sleep -Milliseconds 200
                }
            } else {
                Write-Notice 'Starting loopMIDI...'
            }
            Start-Process -FilePath $LoopMidiExe -WindowStyle Minimized | Out-Null
            $startDeadline = (Get-Date).AddSeconds(5)
            while ((Get-Date) -lt $startDeadline) {
                Start-Sleep -Milliseconds 250
                $live = @(Get-Process -Name 'loopMIDI' -ErrorAction SilentlyContinue)
                if ($live.Count -gt 0 -and ($startDeadline - (Get-Date)).TotalSeconds -le 2.5) {
                    break
                }
            }
        }
    }

    try {
        if ($env:OS -ne 'Windows_NT') {
            throw "fl-studio-agent install.ps1 requires Windows (detected OS='$($env:OS)'). On macOS, run: $MacInstallCommand"
        }

        $isAdmin = Test-IsAdministrator
        if (-not $isAdmin) {
            if ($InitiatingUser -or $LogPath) {
                throw "Administrator privileges were not granted. Open PowerShell as Administrator on your own Windows user account and rerun: irm $InstallScriptUrl | iex"
            }
            if (-not $NoElevate) {
                if (-not (Test-InteractiveSession)) {
                    throw "Administrator privileges are required (FL Studio's plugin folder is under Program Files), and this session cannot open an interactive UAC prompt. Open PowerShell as Administrator on your own Windows user account and rerun: irm $InstallScriptUrl | iex"
                }
                $currentUser = if ($env:USERNAME) { $env:USERNAME } else { 'current user' }
                Write-Host "Requesting Administrator privileges (approve UAC under your own Windows account '$currentUser' so per-user FL Studio settings and MIDI ports land in your profile)..."
                $runId = [guid]::NewGuid().ToString('N')
                $tempScript = Join-Path ([IO.Path]::GetTempPath()) "flmcp-install-$runId.ps1"
                $tempLog = Join-Path ([IO.Path]::GetTempPath()) "flmcp-install-$runId.log"
                [IO.File]::WriteAllText($tempScript, $MyInvocation.MyCommand.ScriptBlock.ToString(), $Utf8NoBom)
                try {
                    $childArgs = @(
                        '-NoProfile',
                        '-ExecutionPolicy', 'Bypass',
                        '-File', (Format-Win32Arg $tempScript),
                        '-NoElevate',
                        '-Package', (Format-Win32Arg $Package),
                        '-InitiatingUser', (Format-Win32Arg $currentUser),
                        '-LogPath', (Format-Win32Arg $tempLog)
                    )
                    if ($StopFL) {
                        $childArgs += '-StopFL'
                    }
                    foreach ($arg in @($RemainingArgs)) {
                        $childArgs += (Format-Win32Arg $arg)
                    }
                    try {
                        $elevated = Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList ($childArgs -join ' ') -Wait -PassThru
                    } catch {
                        throw "Administrator elevation was cancelled or failed ($($_.Exception.Message)). Open PowerShell as Administrator on your own Windows user account and rerun: irm $InstallScriptUrl | iex"
                    }
                    if (Test-Path -LiteralPath $tempLog) {
                        $captured = [IO.File]::ReadAllText($tempLog, $Utf8NoBom)
                        if ($captured) {
                            Write-Host ($captured.TrimEnd("`r", "`n"))
                        }
                    }
                    $global:LASTEXITCODE = $elevated.ExitCode
                    return [int]$elevated.ExitCode
                } finally {
                    Remove-Item -LiteralPath $tempScript -Force -ErrorAction SilentlyContinue
                    Remove-Item -LiteralPath $tempLog -Force -ErrorAction SilentlyContinue
                }
            }
        }

        if ($InitiatingUser -and $env:USERNAME -and ($InitiatingUser -ne $env:USERNAME)) {
            Write-Notice "WARNING: Elevated as '$env:USERNAME' instead of '$InitiatingUser'. Per-user FL Studio scripts, HKCU MIDI settings, and loopMIDI ports are being configured for '$env:USERNAME'. If FL Studio runs under '$InitiatingUser', rerun from an Administrator PowerShell under '$InitiatingUser'."
        }

        Ensure-FLClosed
        $uvxExe = Ensure-Uvx
        $loopMidiExe = Install-LoopMidi
        Configure-LoopMidi -LoopMidiExe $loopMidiExe

        $uvxArgs = @('--python', '3.12', '--from', $Package, 'fl-mcp-install')
        if ($RemainingArgs -and @($RemainingArgs).Count -gt 0) {
            $uvxArgs += $RemainingArgs
        }

        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            if ($LogPath) {
                & $uvxExe @uvxArgs 2>&1 | ForEach-Object {
                    Write-Notice "$_"
                }
            } else {
                # Uncaptured output would join this block's return value, which is the exit code.
                & $uvxExe @uvxArgs | Out-Host
            }
            $code = if (Test-Path Variable:LASTEXITCODE) { [int]$LASTEXITCODE } else { 0 }
        } finally {
            $ErrorActionPreference = $prevEap
        }
        $global:LASTEXITCODE = $code
        if ($MyInvocation.MyCommand.CommandType -eq 'ExternalScript') {
            exit $code
        }
        return $code
    } catch {
        if ($LogPath) {
            [IO.File]::AppendAllText($LogPath, "ERROR: $($_.Exception.Message)" + [Environment]::NewLine, $Utf8NoBom)
            $global:LASTEXITCODE = 1
            if ($MyInvocation.MyCommand.CommandType -eq 'ExternalScript') {
                exit 1
            }
            return 1
        }
        throw
    }
}

$invokedFromFile = (Test-Path Variable:PSCommandPath) -and (-not [string]::IsNullOrEmpty($PSCommandPath))
$forward = @{
    NoElevate      = [bool]$NoElevate
    StopFL         = [bool]$StopFL
    Package        = $Package
    InitiatingUser = $InitiatingUser
    LogPath        = $LogPath
}
if ($RemainingArgs -and @($RemainingArgs).Count -gt 0) {
    $forward['RemainingArgs'] = $RemainingArgs
}
$exitCode = & $flmcpBootstrap @forward
$global:LASTEXITCODE = [int]$exitCode
if ($invokedFromFile) {
    if ($exitCode -ne 0) {
        exit $exitCode
    }
} elseif ($exitCode -ne 0) {
    throw "fl-mcp-install exited with code $exitCode."
}
