#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Installs the OfficePresence client as a Windows Service using NSSM.

.DESCRIPTION
    NSSM (https://nssm.cc) wraps an arbitrary executable/script as a proper Windows
    Service: auto-start at boot, auto-restart if it ever crashes, output redirected to
    a log file. Download nssm.exe yourself (it's a single small .exe, no installer)
    and pass its path here.

    Two ways to run the client, pick one:

    A) Plain Python (simplest to maintain/update — just edit the .py and restart the
       service). Needs Python 3.11+ with `pip install -r requirements.txt` done, either
       system-wide or via a portable/embeddable Python you ship alongside the code.
       Use -PythonExe and -ScriptPath.

    B) A standalone .exe built with PyInstaller (no Python install needed on the
       workstation) — see deploy/build-client.ps1. Use -ExePath.

.EXAMPLE
    # Option A: plain Python
    .\install-client.ps1 -NssmPath "C:\Tools\nssm.exe" `
        -PythonExe "C:\Program Files\OfficePresence\python\python.exe" `
        -ScriptPath "C:\Program Files\OfficePresence\Client\client_agent.py"

.EXAMPLE
    # Option B: frozen exe
    .\install-client.ps1 -NssmPath "C:\Tools\nssm.exe" -ExePath "C:\Program Files\OfficePresence\Client\OfficePresenceClient.exe"
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$NssmPath,

    [string]$PythonExe,
    [string]$ScriptPath,
    [string]$ExePath,

    [string]$ServiceName = "OfficePresenceClient",
    [string]$DisplayName = "Office Presence Client",
    [string]$LogFolder = "C:\ProgramData\OfficePresence\logs"
)

if (-not (Test-Path $NssmPath)) {
    throw "nssm.exe not found at '$NssmPath'. Download it from https://nssm.cc/download first."
}

if ($ExePath) {
    if (-not (Test-Path $ExePath)) { throw "ExePath '$ExePath' not found." }
    $appPath = $ExePath
    $appArgs = ""
    $appDir = Split-Path $ExePath -Parent
} elseif ($PythonExe -and $ScriptPath) {
    if (-not (Test-Path $PythonExe)) { throw "PythonExe '$PythonExe' not found." }
    if (-not (Test-Path $ScriptPath)) { throw "ScriptPath '$ScriptPath' not found." }
    $appPath = $PythonExe
    $appArgs = "`"$ScriptPath`""
    $appDir = Split-Path $ScriptPath -Parent
} else {
    throw "Provide either -ExePath, or both -PythonExe and -ScriptPath."
}

New-Item -ItemType Directory -Force -Path $LogFolder | Out-Null

if (Get-Service -Name $ServiceName -ErrorAction SilentlyContinue) {
    Write-Host "Service '$ServiceName' already exists; removing it first."
    & $NssmPath stop $ServiceName confirm | Out-Null
    & $NssmPath remove $ServiceName confirm | Out-Null
    Start-Sleep -Seconds 1
}

& $NssmPath install $ServiceName $appPath $appArgs
& $NssmPath set $ServiceName AppDirectory $appDir
& $NssmPath set $ServiceName DisplayName $DisplayName
& $NssmPath set $ServiceName Description "Periodically reports this workstation's active user to the office presence server."
& $NssmPath set $ServiceName Start SERVICE_AUTO_START
& $NssmPath set $ServiceName AppExit Default Restart
& $NssmPath set $ServiceName AppRestartDelay 5000
& $NssmPath set $ServiceName AppStdout (Join-Path $LogFolder "client-service-stdout.log")
& $NssmPath set $ServiceName AppStderr (Join-Path $LogFolder "client-service-stderr.log")
& $NssmPath set $ServiceName AppRotateFiles 1
& $NssmPath set $ServiceName AppRotateBytes 1048576

# LocalSystem (NSSM's default) is what's needed here: it's the account that can query
# WHICH interactive user is logged on via the Terminal Services API, which a regular
# user account cannot do for other sessions.

& $NssmPath start $ServiceName

Write-Host "Installed and started '$ServiceName'. Check status with: Get-Service $ServiceName"
Write-Host "Logs: $LogFolder"
