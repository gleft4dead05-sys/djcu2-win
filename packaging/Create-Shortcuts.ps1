<#
.SYNOPSIS
    Creates or removes Start Menu and Desktop shortcuts for portable DJCU2-Win.
.DESCRIPTION
    Per-user shortcut installer requiring no administrator privileges.
#>
param(
    [switch]$DesktopOnly,
    [switch]$StartMenuOnly,
    [switch]$Remove
)

$ErrorActionPreference = "Stop"

$AppDir = $PSScriptRoot
$ExePath = Join-Path $AppDir "DJCU2-Win.exe"
$IconCandidate = Join-Path $AppDir "_internal\djcu2\assets\djcu2.ico"

$StartMenuDir = [Environment]::GetFolderPath("Programs")
$DesktopDir = [Environment]::GetFolderPath("Desktop")
$StartMenuLink = Join-Path $StartMenuDir "DJCU2-Win.lnk"
$DesktopLink = Join-Path $DesktopDir "DJCU2-Win.lnk"

$Targets = @()
if ($DesktopOnly -and -not $StartMenuOnly) {
    $Targets = @($DesktopLink)
}
elseif ($StartMenuOnly -and -not $DesktopOnly) {
    $Targets = @($StartMenuLink)
}
else {
    $Targets = @($StartMenuLink, $DesktopLink)
}

if ($Remove) {
    foreach ($lnk in $Targets) {
        if (Test-Path $lnk) {
            Remove-Item -Path $lnk -Force
            Write-Host "Removed shortcut: $lnk"
        }
    }
    exit 0
}

if (-not (Test-Path $ExePath)) {
    throw "DJCU2-Win.exe not found next to Create-Shortcuts.ps1 at: $ExePath"
}

$IconLocation = if (Test-Path $IconCandidate) { "$IconCandidate,0" } else { "$ExePath,0" }
$Shell = New-Object -ComObject WScript.Shell

foreach ($lnk in $Targets) {
    $parent = Split-Path -Parent $lnk
    if (-not (Test-Path $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $shortcut = $Shell.CreateShortcut($lnk)
    $shortcut.TargetPath = $ExePath
    $shortcut.WorkingDirectory = $AppDir
    $shortcut.Description = "DJCU2-Win - DJ Conversion Utility 2 for Windows"
    $shortcut.IconLocation = $IconLocation
    $shortcut.Save()
    Write-Host "Created shortcut: $lnk"
}
