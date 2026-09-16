<#
.SYNOPSIS
    GPO computer-startup-script wrapper for the OfficePresence client.

.DESCRIPTION
    Meant to run as a Computer Configuration \ Startup script (runs as SYSTEM, before
    any user logs on — exactly the privilege level needed to install a service).

    Idempotent and cheap on repeat boots: does nothing once this machine already has
    the current package version installed and running, so it's safe to leave attached
    to a GPO indefinitely. Bump $PackageVersion below whenever you rebuild/re-push a
    new client (new config, new .exe, etc.) — every machine will then pick it up on its
    next boot.

    Adjust $SourceRoot to wherever you put the package (see deploy/gpo notes in the
    README) — typically SYSVOL or a dedicated read-only file share.
#>

$ErrorActionPreference = 'Stop'

# ---- adjust these two for your environment ---------------------------------
$SourceRoot     = '\\wsp.local\SYSVOL\wsp.local\scripts\OfficePresenceClient'
$PackageVersion = '1'
# ------------------------------------------------------------------------------

$LocalRoot   = 'C:\Program Files\OfficePresence\Client'
$NssmPath    = 'C:\Program Files\OfficePresence\nssm.exe'
$ServiceName = 'OfficePresenceClient'
$VersionMarker = Join-Path $LocalRoot '.deployed-version'
$LogFile = 'C:\ProgramData\OfficePresence\logs\gpo-deploy.log'

New-Item -ItemType Directory -Force -Path (Split-Path $LogFile) | Out-Null
function Log($msg) {
    "$(Get-Date -Format s)  $msg" | Out-File -FilePath $LogFile -Append -Encoding utf8
}

try {
    $service = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    $currentVersion = if (Test-Path $VersionMarker) { Get-Content $VersionMarker -ErrorAction SilentlyContinue } else { $null }

    if ($service -and $service.Status -eq 'Running' -and $currentVersion -eq $PackageVersion) {
        Log "Already up to date (version $PackageVersion, service running). Nothing to do."
        exit 0
    }

    Log "Deploying package version $PackageVersion (service present: $([bool]$service), current version: '$currentVersion')."

    if (-not (Test-Path $SourceRoot)) {
        Log "ERROR: source '$SourceRoot' is not reachable from this machine. Aborting."
        exit 1
    }

    New-Item -ItemType Directory -Force -Path $LocalRoot | Out-Null
    Copy-Item -Path (Join-Path $SourceRoot 'OfficePresenceClient.exe') -Destination $LocalRoot -Force
    Copy-Item -Path (Join-Path $SourceRoot 'config.json') -Destination $LocalRoot -Force
    Copy-Item -Path (Join-Path $SourceRoot 'install-client.ps1') -Destination $LocalRoot -Force

    if (-not (Test-Path $NssmPath)) {
        New-Item -ItemType Directory -Force -Path (Split-Path $NssmPath) | Out-Null
        Copy-Item -Path (Join-Path $SourceRoot 'nssm.exe') -Destination $NssmPath -Force
    }

    & (Join-Path $LocalRoot 'install-client.ps1') `
        -NssmPath $NssmPath `
        -ExePath (Join-Path $LocalRoot 'OfficePresenceClient.exe') `
        *>> $LogFile

    Set-Content -Path $VersionMarker -Value $PackageVersion
    Log "Deployment finished OK."
}
catch {
    Log "ERROR: $($_.Exception.Message)"
    exit 1
}
