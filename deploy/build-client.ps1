#Requires -Version 5
<#
.SYNOPSIS
    Builds a standalone OfficePresenceClient.exe with PyInstaller, so the client can be
    deployed to workstations that don't have Python installed.

.DESCRIPTION
    Run this once, on any machine with Python + the project's requirements installed
    (doesn't have to be a workstation — a build machine is fine). The output exe in
    dist\ is then copied to each workstation, alongside its own config.json.

    Run from the repository root (the folder containing common\, client\, server\).
#>
param(
    [string]$OutputName = "OfficePresenceClient"
)

pip install -r requirements-client.txt
pip install pyinstaller

pyinstaller --onefile --noconsole --name $OutputName `
    --paths . `
    --hidden-import win32timezone `
    client\client_agent.py

Write-Host ""
Write-Host "Built: dist\$OutputName.exe"
Write-Host "Copy this exe next to a config.json (see client\config.json for the template) on each workstation."
