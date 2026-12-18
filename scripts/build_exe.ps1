<#
.SYNOPSIS
    Builds a self-contained portable Windows x64 release bundle for DJCU2-Win.
.DESCRIPTION
    Creates dist\DJCU2-Win-v2.2.0-win-x64\ containing DJCU2-Win.exe (GUI),
    djcu2-cli.exe (CLI), shared _internal\ runtime/Qt6/mutagen/SQLite deps,
    README.md, QUICKSTART.txt, plus DJCU2-Win-v2.2.0-win-x64.zip and .sha256.
#>
param(
    [switch]$SkipClean
)

$ErrorActionPreference = "Stop"
$ScriptsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptsDir
$ReleaseName = "DJCU2-Win-v2.2.0-win-x64"
$DistRoot = Join-Path $ProjectRoot "dist"
$BundleDir = Join-Path $DistRoot $ReleaseName
$ZipPath = Join-Path $DistRoot "$ReleaseName.zip"
$ShaPath = Join-Path $DistRoot "$ReleaseName.zip.sha256"
$BuildDir = Join-Path $ProjectRoot "build"

Push-Location $ProjectRoot

try {
    $Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $Python)) {
        throw "Virtual environment not found at $Python"
    }

    & $Python -m pip show pyinstaller | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Installing PyInstaller into .venv..."
        & $Python -m pip install "pyinstaller>=6.0.0"
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to install pyinstaller"
        }
    }

    $IconPath = Join-Path $ProjectRoot "djcu2\assets\djcu2.ico"
    if (-not (Test-Path $IconPath)) {
        Write-Host "Generating djcu2.ico..."
        & $Python (Join-Path $ScriptsDir "generate_icon.py")
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to generate djcu2.ico"
        }
    }

    if (-not $SkipClean) {
        foreach ($path in @($BuildDir, $BundleDir, $ZipPath, $ShaPath)) {
            if (Test-Path $path) {
                Remove-Item -Path $path -Recurse -Force
            }
        }
    }

    $SpecPath = Join-Path $ProjectRoot "packaging\djcu2.spec"
    Write-Host "Building standalone bundle via PyInstaller..."
    & $Python -m PyInstaller --noconfirm --clean $SpecPath
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed with exit code $LASTEXITCODE"
    }

    if (-not (Test-Path (Join-Path $BundleDir "DJCU2-Win.exe"))) {
        throw "Missing DJCU2-Win.exe in $BundleDir"
    }
    if (-not (Test-Path (Join-Path $BundleDir "djcu2-cli.exe"))) {
        throw "Missing djcu2-cli.exe in $BundleDir"
    }

    Copy-Item -Path (Join-Path $ProjectRoot "README.md") -Destination (Join-Path $BundleDir "README.md") -Force
    Copy-Item -Path (Join-Path $ProjectRoot "LICENSE") -Destination (Join-Path $BundleDir "LICENSE") -Force
    Copy-Item -Path (Join-Path $ProjectRoot "THIRD_PARTY_LICENSES.txt") -Destination (Join-Path $BundleDir "THIRD_PARTY_LICENSES.txt") -Force
    Copy-Item -Path (Join-Path $ProjectRoot "CHANGELOG.md") -Destination (Join-Path $BundleDir "CHANGELOG.md") -Force
    Copy-Item -Path (Join-Path $ProjectRoot "packaging\Create-Shortcuts.ps1") -Destination (Join-Path $BundleDir "Create-Shortcuts.ps1") -Force

    $QuickstartText = @"
DJCU2-Win v2.2.0 (Portable Windows x64)
=======================================

No Python installation or extra downloads required -- all Python, PySide6/Qt6,
mutagen, bundled FFmpeg (EBU R128 volume normalization), SQLite, and
Microsoft VC++ runtime dependencies are included inside _internal\.

Launch Desktop GUI:
  Double-click DJCU2-Win.exe

Create Start Menu & Desktop Shortcuts (Optional, no admin required):
  powershell -ExecutionPolicy Bypass -File .\Create-Shortcuts.ps1

Run CLI commands (PowerShell / cmd):
  .\djcu2-cli.exe --version
  .\djcu2-cli.exe detect
  .\djcu2-cli.exe update
  .\djcu2-cli.exe usb drives
  .\djcu2-cli.exe usb sync D:\ --mode add_rekordbox_to_engine_usb
  .\djcu2-cli.exe mashup --demo
  .\djcu2-cli.exe transitions --demo
  .\djcu2-cli.exe set design --demo --name "Club Set"
  .\djcu2-cli.exe convert --from rekordbox_xml --source C:\path\rekordbox.xml --to traktor_nml=C:\out\collection.nml

Volume Normalization Examples (-9.0 LUFS / -1.0 dBTP club default):
  .\djcu2-cli.exe convert --from rekordbox_xml --source C:\path\rekordbox.xml --to traktor_nml=C:\out\collection.nml --normalize metadata --target-lufs -9.0
  .\djcu2-cli.exe usb sync D:\ --from rekordbox_xml --source C:\path\rekordbox.xml --normalize both --target-lufs -9.0 --true-peak -1.0 --write-replaygain-tags

Important:
  Keep DJCU2-Win.exe, djcu2-cli.exe, and the _internal\ folder together.
  All source DJ libraries are opened strictly read-only, original audio files
  are never overwritten in audio-normalization mode, and automatic backups
  are saved under %LOCALAPPDATA%\DJCU2-Win\backups unless --no-backup is passed.
"@
    Set-Content -Path (Join-Path $BundleDir "QUICKSTART.txt") -Value $QuickstartText -Encoding UTF8

    Write-Host "Creating portable ZIP archive and SHA-256 checksum..."
    $PackScript = @'
import hashlib
import os
import sys
import zipfile
from pathlib import Path

bundle_dir = Path(sys.argv[1])
zip_path = Path(sys.argv[2])
sha_path = Path(sys.argv[3])
top_name = bundle_dir.name

with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    for root, _, files in os.walk(bundle_dir):
        root_p = Path(root)
        for fname in sorted(files):
            fp = root_p / fname
            arcname = f"{top_name}/{fp.relative_to(bundle_dir).as_posix()}"
            zf.write(fp, arcname=arcname)

h = hashlib.sha256()
with zip_path.open("rb") as fh:
    while True:
        chunk = fh.read(1024 * 1024)
        if not chunk:
            break
        h.update(chunk)
digest = h.hexdigest().lower()
sha_path.write_text(f"{digest}  {zip_path.name}\n", encoding="ascii")
print(f"ZIP created: {zip_path} ({zip_path.stat().st_size} bytes)")
print(f"SHA256: {digest}")
'@
    $PackScript | & $Python - "$BundleDir" "$ZipPath" "$ShaPath"
    if ($LASTEXITCODE -ne 0) {
        throw "Failed creating release ZIP / SHA-256"
    }

    $ExpectedSha = ((Get-Content -Path $ShaPath -Raw).Trim().Split()[0]).ToLowerInvariant()
    $ActualSha = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ExpectedSha -ne $ActualSha) {
        throw "SHA-256 verification failed: recorded '$ExpectedSha' != actual '$ActualSha'"
    }
    Write-Host "Verified ZIP SHA-256: $ActualSha"

    # Optional Inno Setup installer build if ISCC.exe is installed
    $IssPath = Join-Path $ProjectRoot "packaging\djcu2.iss"
    $IsccCmd = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
    $IsccPath = if ($IsccCmd) { $IsccCmd.Source } else {
        @(
            "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
            "${env:ProgramFiles}\Inno Setup 6\ISCC.exe"
        ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    }
    if ($IsccPath -and (Test-Path $IssPath)) {
        Write-Host "Building Inno Setup installer via $IsccPath..."
        & $IsccPath $IssPath
        if ($LASTEXITCODE -ne 0) {
            throw "Inno Setup build failed with exit code $LASTEXITCODE"
        }
        $SetupExe = Join-Path $DistRoot "$ReleaseName-Setup.exe"
        if (Test-Path $SetupExe) {
            $SetupSha = (Get-FileHash -Path $SetupExe -Algorithm SHA256).Hash.ToLowerInvariant()
            Set-Content -Path "$SetupExe.sha256" -Value "$SetupSha  $(Split-Path -Leaf $SetupExe)" -Encoding ASCII
            Write-Host "Setup EXE created: $SetupExe (SHA256: $SetupSha)"
        }
    }
    else {
        Write-Host "Note: Inno Setup (ISCC.exe) not found; produced portable ZIP release only."
    }

    $FolderBytes = (Get-ChildItem -Path $BundleDir -Recurse -File | Measure-Object -Property Length -Sum).Sum
    $ZipBytes = (Get-Item $ZipPath).Length
    Write-Host ("Bundle folder size: {0:N2} MB" -f ($FolderBytes / 1MB))
    Write-Host ("Portable ZIP size:  {0:N2} MB" -f ($ZipBytes / 1MB))
    Write-Host "Ready to ship: $ZipPath"
}
finally {
    Pop-Location
}
