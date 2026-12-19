#!/usr/bin/env bash
set -euo pipefail

# Builds a self-contained portable Linux x64 release bundle for DJCU2-Win:
#   dist/DJCU2-Win-v2.4.0-linux-x64/
#   dist/DJCU2-Win-v2.4.0-linux-x64.tar.gz
#   dist/DJCU2-Win-v2.4.0-linux-x64.tar.gz.sha256

SCRIPTS_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "${SCRIPTS_DIR}/.." && pwd)"
VERSION="2.4.0"
RELEASE_NAME="DJCU2-Win-v${VERSION}-linux-x64"
DIST_ROOT="${PROJECT_ROOT}/dist"
BUNDLE_DIR="${DIST_ROOT}/${RELEASE_NAME}"
TAR_PATH="${DIST_ROOT}/${RELEASE_NAME}.tar.gz"
SHA_PATH="${DIST_ROOT}/${RELEASE_NAME}.tar.gz.sha256"
BUILD_DIR="${PROJECT_ROOT}/build"

SKIP_CLEAN=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --skip-clean)
            SKIP_CLEAN=1
            shift
            ;;
        -h|--help)
            echo "Usage: ./scripts/build_linux.sh [--skip-clean]"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

cd "${PROJECT_ROOT}"

if [[ -n "${PYTHON:-}" ]]; then
    PYTHON_BIN="${PYTHON}"
elif [[ -x "${PROJECT_ROOT}/.venv/bin/python" ]]; then
    PYTHON_BIN="${PROJECT_ROOT}/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
else
    echo "Error: Python 3 interpreter not found." >&2
    exit 1
fi

if ! "${PYTHON_BIN}" -m pip show pyinstaller >/dev/null 2>&1; then
    echo "Installing PyInstaller..."
    "${PYTHON_BIN}" -m pip install "pyinstaller>=6.0.0"
fi

if [[ ! -f "${PROJECT_ROOT}/djcu2/assets/djcu2.png" || ! -f "${PROJECT_ROOT}/djcu2/assets/djcu2.ico" ]]; then
    echo "Generating djcu2.png and djcu2.ico..."
    QT_QPA_PLATFORM=offscreen "${PYTHON_BIN}" "${SCRIPTS_DIR}/generate_icon.py"
fi

if [[ "${SKIP_CLEAN}" -eq 0 ]]; then
    rm -rf "${BUILD_DIR}" "${BUNDLE_DIR}" "${TAR_PATH}" "${SHA_PATH}"
fi

echo "Building standalone Linux bundle via PyInstaller..."
"${PYTHON_BIN}" -m PyInstaller --noconfirm --clean "${PROJECT_ROOT}/packaging/djcu2_linux.spec"

if [[ ! -f "${BUNDLE_DIR}/DJCU2-Win" ]]; then
    echo "Error: Missing DJCU2-Win binary in ${BUNDLE_DIR}" >&2
    exit 1
fi
if [[ ! -f "${BUNDLE_DIR}/djcu2-cli" ]]; then
    echo "Error: Missing djcu2-cli binary in ${BUNDLE_DIR}" >&2
    exit 1
fi

chmod +x "${BUNDLE_DIR}/DJCU2-Win" "${BUNDLE_DIR}/djcu2-cli"

for doc_file in README.md LICENSE THIRD_PARTY_LICENSES.txt CHANGELOG.md; do
    if [[ -f "${PROJECT_ROOT}/${doc_file}" ]]; then
        cp -f "${PROJECT_ROOT}/${doc_file}" "${BUNDLE_DIR}/${doc_file}"
    fi
done

cp -f "${PROJECT_ROOT}/packaging/install_linux_desktop.sh" "${BUNDLE_DIR}/install_linux_desktop.sh"
chmod +x "${BUNDLE_DIR}/install_linux_desktop.sh"
cp -f "${PROJECT_ROOT}/packaging/djcu2-win.desktop" "${BUNDLE_DIR}/djcu2-win.desktop"

cat > "${BUNDLE_DIR}/QUICKSTART.txt" <<'EOF'
DJCU2-Win v2.4.0 (Portable Linux x64)
=====================================

No Python installation required -- Python, PySide6/Qt6, mutagen, bundled FFmpeg
(EBU R128 volume normalization), and SQLite dependencies are included inside _internal/.

Launch Desktop GUI:
  ./DJCU2-Win

Install Application Menu Entry, Icon & ~/.local/bin/djcu2-cli Symlink (No sudo):
  ./install_linux_desktop.sh

Uninstall Desktop Integration:
  ./install_linux_desktop.sh --uninstall

Run CLI commands:
  ./djcu2-cli --version
  ./djcu2-cli detect
  ./djcu2-cli update
  ./djcu2-cli usb drives
  ./djcu2-cli usb sync /media/$USER/DJUSB --mode add_rekordbox_to_engine_usb
  ./djcu2-cli mashup --demo
  ./djcu2-cli transitions --demo
  ./djcu2-cli set design --demo --name "Club Set"
  ./djcu2-cli convert --from rekordbox_xml --source ~/rekordbox.xml --to traktor_nml=~/out/collection.nml

Volume Normalization Examples (-9.0 LUFS / -1.0 dBTP club default):
  ./djcu2-cli convert --from rekordbox_xml --source ~/rekordbox.xml --to traktor_nml=~/out/collection.nml --normalize metadata --target-lufs -9.0
  ./djcu2-cli usb sync /media/$USER/DJUSB --from rekordbox_xml --source ~/rekordbox.xml --normalize both --target-lufs -9.0 --true-peak -1.0 --write-replaygain-tags

Linux System Libraries Note (Ubuntu / Debian):
  If Qt6 reports a missing XCB/EGL library on a minimal desktop, install:
    sudo apt-get install -y libegl1 libgl1 libxkbcommon0 libxcb-cursor0 libdbus-1-3 libpulse0

Important:
  Keep DJCU2-Win, djcu2-cli, and the _internal/ directory together.
  All source DJ libraries are opened strictly read-only, original audio files
  are never overwritten in audio-normalization mode, and automatic backups
  are saved under ${XDG_DATA_HOME:-~/.local/share}/djcu2-win/backups unless --no-backup is passed.
EOF

echo "Creating portable tar.gz archive and SHA-256 checksum..."
tar -C "${DIST_ROOT}" -czf "${TAR_PATH}" "${RELEASE_NAME}"

if command -v sha256sum >/dev/null 2>&1; then
    (
        cd "${DIST_ROOT}"
        sha256sum "${RELEASE_NAME}.tar.gz" > "${SHA_PATH}"
        sha256sum -c "${SHA_PATH}"
    )
else
    "${PYTHON_BIN}" - "${TAR_PATH}" "${SHA_PATH}" <<'PY'
import hashlib
import sys
from pathlib import Path

tar_path = Path(sys.argv[1])
sha_path = Path(sys.argv[2])
h = hashlib.sha256()
with tar_path.open("rb") as fh:
    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
        h.update(chunk)
digest = h.hexdigest().lower()
sha_path.write_text(f"{digest}  {tar_path.name}\n", encoding="ascii")

recorded = sha_path.read_text(encoding="ascii").strip().split()[0].lower()
assert recorded == digest, f"SHA-256 mismatch: {recorded} != {digest}"
print(f"Verified TAR.GZ SHA-256: {digest}")
PY
fi

echo "Bundle created: ${BUNDLE_DIR}"
echo "Archive created: ${TAR_PATH}"
echo "Checksum verified: ${SHA_PATH}"
