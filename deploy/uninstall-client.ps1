#Requires -RunAsAdministrator
param(
    [Parameter(Mandatory = $true)]
    [string]$NssmPath,
    [string]$ServiceName = "OfficePresenceClient"
)

if (Get-Service -Name $ServiceName -ErrorAction SilentlyContinue) {
    & $NssmPath stop $ServiceName confirm | Out-Null
    & $NssmPath remove $ServiceName confirm | Out-Null
    Write-Host "Removed service '$ServiceName'."
} else {
    Write-Host "Service '$ServiceName' is not installed."
}
