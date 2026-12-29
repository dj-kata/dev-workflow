# Owner only, reviewed independent WSL installation. Does not start the CLI.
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
$link = Join-Path $desktop 'P13 Standing policy plan.lnk'
if (Test-Path -LiteralPath $link) { throw 'Shortcut already exists; no overwrite.' }
$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
if (-not (Test-Path -LiteralPath $wsl)) { throw 'WSL unavailable.' }
$script = "/home/$OwnerUser/.local/lib/dev-workflow-p13-plan/tools/project_standing_plan.py"
$arguments = "--distribution $Distribution --user $OwnerUser --cd ~ --exec /usr/bin/python3 -E -s -B $script --hold-on-exit menu"
$w = New-Object -ComObject WScript.Shell
$temp = Join-Path $desktop ('.p13-' + [Guid]::NewGuid().ToString('N') + '.lnk')
if (Test-Path -LiteralPath $temp) { throw 'Temporary shortcut exists.' }
try {
    $s = $w.CreateShortcut($temp)
    $s.TargetPath = $wsl
    $s.Arguments = $arguments
    $s.WorkingDirectory = $desktop
    $s.Description = 'P13 owner only: local proposal, no remote changes'
    $s.Save()
    $check = $w.CreateShortcut($temp)
    if ($check.TargetPath -ine $wsl -or $check.Arguments -cne $arguments -or
        $check.WorkingDirectory -ine $desktop) { throw 'Shortcut validation failed.' }
    [IO.File]::Move($temp, $link)
    Write-Output $link
} finally {
    if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp }
}
