#!/usr/bin/env bash
set -euo pipefail

# User-local Freedesktop desktop entry, icon, and optional CLI symlink installer
# for DJCU2-Win on Linux. No sudo/root privileges required.

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
APPS_DIR="${DATA_HOME}/applications"
ICON_DIR="${DATA_HOME}/icons/hicolor/256x256/apps"
BIN_DIR="${HOME}/.local/bin"

DESKTOP_DEST="${APPS_DIR}/djcu2-win.desktop"
ICON_DEST="${ICON_DIR}/djcu2-win.png"
CLI_LINK="${BIN_DIR}/djcu2-cli"

UNINSTALL=0
CREATE_CLI_SYMLINK=1
BUNDLE_DIR="${SCRIPT_DIR}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --uninstall)
            UNINSTALL=1
            shift
            ;;
        --no-cli-symlink)
            CREATE_CLI_SYMLINK=0
            shift
            ;;
        --bundle-dir)
            BUNDLE_DIR="$(cd -- "$2" && pwd)"
            shift 2
            ;;
        -h|--help)
            cat <<'USAGE'
Usage: ./install_linux_desktop.sh [OPTIONS]

Installs the DJCU2-Win application launcher, 256x256 icon, and optional
~/.local/bin/djcu2-cli symlink for the current user (no sudo required).

Options:
  --bundle-dir DIR     Path to extracted DJCU2-Win Linux bundle (default: script directory)
  --no-cli-symlink     Skip creating ~/.local/bin/djcu2-cli symlink
  --uninstall          Remove desktop entry, icon, and ~/.local/bin/djcu2-cli symlink
  -h, --help           Show this help message
USAGE
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

if [[ "${UNINSTALL}" -eq 1 ]]; then
    rm -f "${DESKTOP_DEST}" "${ICON_DEST}"
    if [[ -L "${CLI_LINK}" ]]; then
        rm -f "${CLI_LINK}"
    fi
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "${APPS_DIR}" >/dev/null 2>&1 || true
    fi
    echo "Uninstalled DJCU2-Win desktop integration."
    exit 0
fi

# Resolve GUI executable (standalone binary in bundle dir, or source-tree djcu2.sh)
if [[ -x "${BUNDLE_DIR}/DJCU2-Win" ]]; then
    GUI_EXEC="\"${BUNDLE_DIR}/DJCU2-Win\" %f"
    WORK_DIR="${BUNDLE_DIR}"
elif [[ -x "${BUNDLE_DIR}/../djcu2.sh" ]]; then
    REPO_DIR="$(cd -- "${BUNDLE_DIR}/.." && pwd)"
    GUI_EXEC="\"${REPO_DIR}/djcu2.sh\" gui"
    WORK_DIR="${REPO_DIR}"
else
    echo "Error: Could not locate DJCU2-Win executable in ${BUNDLE_DIR}" >&2
    exit 1
fi

# Resolve PNG icon
ICON_SRC=""
for candidate in \
    "${BUNDLE_DIR}/_internal/djcu2/assets/djcu2.png" \
    "${BUNDLE_DIR}/djcu2/assets/djcu2.png" \
    "${BUNDLE_DIR}/djcu2.png" \
    "${BUNDLE_DIR}/../djcu2/assets/djcu2.png"; do
    if [[ -f "${candidate}" ]]; then
        ICON_SRC="${candidate}"
        break
    fi
done

mkdir -p "${APPS_DIR}" "${ICON_DIR}"

if [[ -n "${ICON_SRC}" ]]; then
    cp -f "${ICON_SRC}" "${ICON_DEST}"
    echo "Installed icon: ${ICON_DEST}"
else
    echo "Warning: djcu2.png not found; desktop entry will reference icon name 'djcu2-win'." >&2
fi

cat > "${DESKTOP_DEST}" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=DJCU2-Win
GenericName=DJ Library Converter
Comment=Multi-format DJ Library Converter, Dual USB Sync, Set Designer & Mashup Finder
Exec=${GUI_EXEC}
Path=${WORK_DIR}
Icon=djcu2-win
Terminal=false
Categories=AudioVideo;Audio;Music;
Keywords=DJ;Rekordbox;Engine DJ;Traktor;Serato;VirtualDJ;USB;Mashup;
StartupWMClass=DJCU2-Win
EOF
chmod 644 "${DESKTOP_DEST}"
echo "Installed desktop entry: ${DESKTOP_DEST}"

if [[ "${CREATE_CLI_SYMLINK}" -eq 1 && -x "${BUNDLE_DIR}/djcu2-cli" ]]; then
    mkdir -p "${BIN_DIR}"
    ln -sf "${BUNDLE_DIR}/djcu2-cli" "${CLI_LINK}"
    echo "Linked CLI binary: ${CLI_LINK} -> ${BUNDLE_DIR}/djcu2-cli"
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${APPS_DIR}" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "${DATA_HOME}/icons/hicolor" >/dev/null 2>&1 || true
fi

echo "DJCU2-Win Linux desktop integration complete."
