#Requires -Version 5
<#
.SYNOPSIS
    Builds a standalone agent.exe with PyInstaller, so the client can be
    deployed to workstations that don't have Python installed.

.DESCRIPTION
    Run this once, on any machine with Python + the project's requirements installed
    (doesn't have to be a workstation — a build machine is fine). The output exe in
    dist\ is then copied to each workstation, alongside its own config.json.

    Run from the repository root (the folder containing common\, client\, server\).
#>
param(
    [string]$OutputName = "agent",
    [string]$HelperName = "opidle"
)

pip install -r requirements-client.txt
pip install pyinstaller

pyinstaller --onefile --noconsole --name $OutputName `
    --paths . `
    --hidden-import win32timezone `
    client\client_agent.py

# Second, tiny program: the "idle probe". The main agent (running as SYSTEM / from GPO)
# launches it inside the logged-in user's session; it reports the user's idle time back
# through its exit code. Put it in the same folder as the main exe.
pyinstaller --onefile --noconsole --name $HelperName `
    --paths . `
    client\idle_probe.py

Write-Host ""
Write-Host "Built: dist\$OutputName.exe  and  dist\$HelperName.exe"
Write-Host "Copy BOTH exe files into the same folder on each workstation, next to config.json (see client\config.json)."
