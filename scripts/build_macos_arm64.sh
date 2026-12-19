#!/usr/bin/env bash
# Build, verify, ad-hoc sign, smoke-test, and package DJCU2-Win for macOS Apple Silicon (arm64).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

APP_NAME="DJCU2-Win"
APP_VERSION="2.4.0"
ARCH_TAG="macos-arm64"
BUNDLE_PATH="${ROOT_DIR}/dist/${APP_NAME}.app"
DMG_NAME="${APP_NAME}-v${APP_VERSION}-${ARCH_TAG}.dmg"
ZIP_NAME="${APP_NAME}-v${APP_VERSION}-${ARCH_TAG}.zip"
DMG_PATH="${ROOT_DIR}/dist/${DMG_NAME}"
ZIP_PATH="${ROOT_DIR}/dist/${ZIP_NAME}"

# 1. Verify native macOS Apple Silicon (arm64) host
OS_NAME="$(uname -s)"
HOST_ARCH="$(uname -m)"
if [[ "${OS_NAME}" != "Darwin" ]]; then
    echo "ERROR: scripts/build_macos_arm64.sh must run on macOS (detected: ${OS_NAME})." >&2
    exit 1
fi

if [[ "${HOST_ARCH}" != "arm64" ]]; then
    TRANSLATED="$(sysctl -n sysctl.proc_translated 2>/dev/null || echo 0)"
    if [[ "${TRANSLATED}" == "1" ]]; then
        echo "ERROR: Running under Rosetta 2 (${HOST_ARCH}). Re-run in a native arm64 shell: arch -arm64 bash scripts/build_macos_arm64.sh" >&2
    else
        echo "ERROR: Apple Silicon (arm64) macOS host required (detected: ${HOST_ARCH})." >&2
    fi
    exit 1
fi

# Resolve Python interpreter (prefer local .venv)
if [[ -x "${ROOT_DIR}/.venv/bin/python" ]]; then
    PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
else
    PYTHON_BIN="$(command -v python3)"
fi

PY_ARCH="$("${PYTHON_BIN}" -c 'import platform; print(platform.machine())')"
if [[ "${PY_ARCH}" != "arm64" ]]; then
    echo "ERROR: Python interpreter (${PYTHON_BIN}) is ${PY_ARCH}, expected native arm64." >&2
    exit 1
fi

echo "==> Building ${APP_NAME} v${APP_VERSION} for macOS Apple Silicon (${HOST_ARCH}) using ${PYTHON_BIN}"

# 2. Ensure macOS icons exist
if [[ ! -f "${ROOT_DIR}/djcu2/assets/djcu2.icns" || ! -f "${ROOT_DIR}/djcu2/assets/djcu2.png" ]]; then
    echo "==> Generating macOS app icons..."
    "${PYTHON_BIN}" "${ROOT_DIR}/scripts/generate_mac_icon.py"
fi

# 3. Build .app bundle via PyInstaller
rm -rf "${ROOT_DIR}/build" "${BUNDLE_PATH}" "${DMG_PATH}" "${ZIP_PATH}" "${DMG_PATH}.sha256" "${ZIP_PATH}.sha256"
"${PYTHON_BIN}" -m PyInstaller --noconfirm --clean "${ROOT_DIR}/packaging/djcu2_mac.spec"

if [[ ! -d "${BUNDLE_PATH}" ]]; then
    echo "ERROR: Expected app bundle not found at ${BUNDLE_PATH}" >&2
    exit 1
fi

GUI_BIN="${BUNDLE_PATH}/Contents/MacOS/${APP_NAME}"
CLI_BIN="${BUNDLE_PATH}/Contents/MacOS/djcu2-cli"

# 4. Verify native arm64 binaries
echo "==> Verifying Apple Silicon arm64 Mach-O binaries..."
for bin_path in "${GUI_BIN}" "${CLI_BIN}"; do
    if [[ ! -x "${bin_path}" ]]; then
        echo "ERROR: Missing executable: ${bin_path}" >&2
        exit 1
    fi
    file "${bin_path}"
    ARCHS="$(lipo -archs "${bin_path}")"
    echo "    lipo -archs: ${ARCHS}"
    if [[ "${ARCHS}" != *"arm64"* ]]; then
        echo "ERROR: Binary is not arm64: ${bin_path} (${ARCHS})" >&2
        exit 1
    fi
done

# 5. Ad-hoc code sign (required on Apple Silicon macOS)
echo "==> Ad-hoc code signing ${BUNDLE_PATH}..."
codesign --force --deep --sign - "${BUNDLE_PATH}"
codesign --verify --deep --strict --verbose=2 "${BUNDLE_PATH}"

# 6. Run bundled CLI and GUI smoke tests
echo "==> Running CLI smoke test..."
"${CLI_BIN}" --version

echo "==> Running GUI smoke test (offscreen)..."
QT_QPA_PLATFORM=offscreen "${GUI_BIN}" --smoke-test

# 7. Create macOS DMG with Applications symlink + QUICKSTART.txt
echo "==> Creating DMG: ${DMG_PATH}"
DMG_STAGE="$(mktemp -d "${TMPDIR:-/tmp}/djcu2-mac-dmg.XXXXXX")"
trap 'rm -rf "${DMG_STAGE}"' EXIT

ditto "${BUNDLE_PATH}" "${DMG_STAGE}/${APP_NAME}.app"
ln -s /Applications "${DMG_STAGE}/Applications"

cat > "${DMG_STAGE}/QUICKSTART.txt" <<'EOF'
DJCU2-Win v2.4.0 (macOS Apple Silicon / arm64)
==============================================

1. Drag DJCU2-Win.app into the Applications folder.
2. First Launch (Ad-Hoc Signed Build):
   If macOS Gatekeeper warns that the app is from an unidentified developer:
   - Right-click DJCU2-Win.app in /Applications and choose "Open", OR
   - Run in Terminal:
       xattr -dr com.apple.quarantine /Applications/DJCU2-Win.app
3. Optional CLI usage:
     /Applications/DJCU2-Win.app/Contents/MacOS/djcu2-cli --help
     /Applications/DJCU2-Win.app/Contents/MacOS/djcu2-cli detect
4. Dual Rekordbox + Engine DJ USB Drives:
   Format USB sticks in Disk Utility using MS-DOS (FAT32), ExFAT, or
   Mac OS Extended (Journaled / HFS+) with Master Boot Record (MBR).
   Avoid APFS and NTFS for standalone CDJ/XDJ and Engine DJ hardware.
5. Automatic Backups:
   Saved under ~/Library/Application Support/DJCU2-Win/backups before
   any target library is overwritten.
EOF

hdiutil create \
    -volname "${APP_NAME} v${APP_VERSION}" \
    -srcfolder "${DMG_STAGE}" \
    -ov \
    -format UDZO \
    "${DMG_PATH}"

# 8. Create ZIP archive preserving macOS symlinks & ad-hoc signatures
echo "==> Creating ZIP: ${ZIP_PATH}"
ditto -c -k --sequesterRsrc --keepParent "${BUNDLE_PATH}" "${ZIP_PATH}"

# 9. Generate SHA-256 checksums
echo "==> Writing SHA-256 checksums..."
(
    cd "${ROOT_DIR}/dist"
    shasum -a 256 "${DMG_NAME}" > "${DMG_NAME}.sha256"
    shasum -a 256 "${ZIP_NAME}" > "${ZIP_NAME}.sha256"
)

echo "==> Build complete!"
ls -lh "${DMG_PATH}" "${DMG_PATH}.sha256" "${ZIP_PATH}" "${ZIP_PATH}.sha256"
