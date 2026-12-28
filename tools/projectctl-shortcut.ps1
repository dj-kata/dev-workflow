# Run by the owner only, after installing a reviewed version in the isolated WSL account.
param(
    [Parameter(Mandatory=$true)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]*$')]
    [string]$Distribution,
    [Parameter(Mandatory=$true)]
    [ValidatePattern('^[a-z_][a-z0-9_-]*$')]
    [string]$OwnerUser
)
$ErrorActionPreference = 'Stop'
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
if (-not $desktop) { throw 'Desktop directory unavailable.' }
$link = Join-Path $desktop 'P12 Project approval.lnk'
if (Test-Path -LiteralPath $link) { throw 'Shortcut exists; no overwrite.' }
$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
if (-not (Test-Path -LiteralPath $wsl)) { throw 'WSL unavailable.' }
$script = "/home/$OwnerUser/.local/lib/dev-workflow-p12/tools/projectctl.py"
# No secret, token, request ID, shell or command substitution in arguments.
$w = New-Object -ComObject WScript.Shell
$s = $w.CreateShortcut($link)
$s.TargetPath = $wsl
$s.Arguments = "--distribution $Distribution --user $OwnerUser --cd ~ --exec /usr/bin/python3 -E -s -B $script menu"
$s.WorkingDirectory = $desktop
$s.Description = 'P12 owner only: confirm request, no unattended approval'
$s.Save()
Write-Output $link
