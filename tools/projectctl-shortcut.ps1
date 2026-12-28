# Run by the owner only, after installing a reviewed version in the isolated WSL account.
param(
    [Parameter(Mandatory=$true)]
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]*$')]
    [string]$Distribution,
    [Parameter(Mandatory=$true)]
    [ValidatePattern('^[a-z_][a-z0-9_-]*$')]
    [string]$OwnerUser,
    [switch]$Update
)
$ErrorActionPreference = 'Stop'
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
if (-not $desktop) { throw 'Desktop directory unavailable.' }
$link = Join-Path $desktop 'P12 Project approval.lnk'
$exists = Test-Path -LiteralPath $link
if ($exists -and -not $Update) { throw 'Shortcut exists; no overwrite without -Update.' }
if ($Update -and -not $exists) { throw 'Shortcut to update is absent.' }
$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
if (-not (Test-Path -LiteralPath $wsl)) { throw 'WSL unavailable.' }
$script = "/home/$OwnerUser/.local/lib/dev-workflow-p12/tools/projectctl.py"
# No secret, token, request ID, shell or command substitution in arguments.
$oldArgs = "--distribution $Distribution --user $OwnerUser --cd ~ --exec /usr/bin/python3 -E -s -B $script menu"
$newArgs = "--distribution $Distribution --user $OwnerUser --cd ~ --exec /usr/bin/python3 -E -s -B $script --hold-on-exit menu"
$w = New-Object -ComObject WScript.Shell
if ($exists) {
    # Do not replace a different app/owner/WSL shortcut or a reparse point.
    $item = Get-Item -LiteralPath $link -Force
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Unrecognized shortcut; no overwrite.'
    }
    $oldHash = (Get-FileHash -LiteralPath $link -Algorithm SHA256).Hash
    $old = $w.CreateShortcut($link)
    if ($old.TargetPath -ine $wsl -or $old.WorkingDirectory -ine $desktop -or
        ($old.Arguments -cne $oldArgs -and $old.Arguments -cne $newArgs)) {
        throw 'Unrecognized shortcut; no overwrite.'
    }
    if ($old.Arguments -ceq $newArgs) {
        Write-Output 'Shortcut already up to date.'
        Write-Output $link
        return
    }
}
$nonce = [Guid]::NewGuid().ToString('N')
$temp = Join-Path $desktop ".p12-$nonce.lnk"
$backup = Join-Path $desktop "P12 Project approval.previous-$nonce.lnk"
if ((Test-Path -LiteralPath $temp) -or (Test-Path -LiteralPath $backup)) {
    throw 'Temporary path exists; no overwrite.'
}
try {
    $s = $w.CreateShortcut($temp)
    $s.TargetPath = $wsl
    $s.Arguments = $newArgs
    $s.WorkingDirectory = $desktop
    $s.Description = 'P12 owner only: confirm request, no unattended approval'
    $s.Save()
    $check = $w.CreateShortcut($temp)
    if ($check.TargetPath -ine $wsl -or $check.Arguments -cne $newArgs -or
        $check.WorkingDirectory -ine $desktop) {
        throw 'Shortcut validation failed.'
    }
    if ($exists) {
        $item = Get-Item -LiteralPath $link -Force
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            (Get-FileHash -LiteralPath $link -Algorithm SHA256).Hash -ne $oldHash) {
            throw 'Shortcut changed; no overwrite.'
        }
        # Replace only the recognized, unchanged link and retain old bytes.
        [IO.File]::Replace($temp, $link, $backup)
        Write-Output "Previous shortcut preserved: $backup"
    } else {
        # File.Move without overwrite fails if another link appeared.
        [IO.File]::Move($temp, $link)
    }
    Write-Output $link
} finally {
    if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp }
}
