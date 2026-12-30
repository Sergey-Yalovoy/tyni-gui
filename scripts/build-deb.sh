#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${REPO_DIR}/dist"
SKIP_BUILD=0
VERSION=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version)
            VERSION="${2:?missing value for --version}"
            shift 2
            ;;
        --out-dir)
            OUT_DIR="${2:?missing value for --out-dir}"
            shift 2
            ;;
        --skip-build)
            SKIP_BUILD=1
            shift
            ;;
        -h|--help)
            cat <<'USAGE'
Usage: scripts/build-deb.sh [--version VER] [--out-dir DIR] [--skip-build]

Builds a Debian/Ubuntu .deb package for tyni-gui (Rust daemon/CLI + GTK4 UI).
USAGE
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

if [[ -z "${VERSION}" ]]; then
    VERSION="$(awk -F'"' '/^version = / { print $2; exit }' "${REPO_DIR}/Cargo.toml")"
fi
if [[ -z "${VERSION}" ]]; then
    echo "Failed to determine package version from Cargo.toml" >&2
    exit 1
fi

ARCH="$(dpkg --print-architecture)"
PKG_NAME="tyni-gui"
OUT_DEB="${OUT_DIR}/${PKG_NAME}_${VERSION}_${ARCH}.deb"

if [[ "${SKIP_BUILD}" -eq 0 ]]; then
    if [[ -f "${HOME}/.cargo/env" ]]; then
        # shellcheck disable=SC1091
        source "${HOME}/.cargo/env"
    fi
    echo "Building Rust release binaries..."
    (cd "${REPO_DIR}" && cargo build --release --offline --locked)
fi

for bin in tynid tyni; do
    if [[ ! -x "${REPO_DIR}/target/release/${bin}" ]]; then
        echo "Missing release binary: ${REPO_DIR}/target/release/${bin}" >&2
        exit 1
    fi
done

STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/tyni-gui-deb.XXXXXX")"
chmod 0755 "${STAGE_DIR}"
umask 022
trap 'rm -rf "${STAGE_DIR}"' EXIT

install -d -m 0755 \
    "${STAGE_DIR}/DEBIAN" \
    "${STAGE_DIR}/usr/bin" \
    "${STAGE_DIR}/usr/share/tyni-gui/python" \
    "${STAGE_DIR}/usr/share/tyni-gui/scripts" \
    "${STAGE_DIR}/usr/lib/systemd/user" \
    "${STAGE_DIR}/usr/share/applications" \
    "${STAGE_DIR}/usr/share/icons/hicolor/scalable/apps" \
    "${STAGE_DIR}/usr/share/metainfo" \
    "${STAGE_DIR}/usr/share/doc/${PKG_NAME}"

# Rust binaries
install -m 0755 "${REPO_DIR}/target/release/tynid" "${STAGE_DIR}/usr/bin/tynid"
install -m 0755 "${REPO_DIR}/target/release/tyni" "${STAGE_DIR}/usr/bin/tyni"
if command -v strip >/dev/null 2>&1; then
    strip --strip-unneeded "${STAGE_DIR}/usr/bin/tynid" "${STAGE_DIR}/usr/bin/tyni"
fi

# Private Python package tree (keeps isolated Python 3.12 venvs clean of sys dist-packages)
cp -a "${REPO_DIR}/python/tyni_gui" "${STAGE_DIR}/usr/share/tyni-gui/python/"
find "${STAGE_DIR}/usr/share/tyni-gui/python" -type d -name "__pycache__" -exec rm -rf {} +
find "${STAGE_DIR}/usr/share/tyni-gui/python" -type f \( -name "*.pyc" -o -name "*.pyo" \) -delete
find "${STAGE_DIR}/usr/share/tyni-gui/python" -type d -exec chmod 0755 {} +
find "${STAGE_DIR}/usr/share/tyni-gui/python" -type f -exec chmod 0644 {} +

# Entrypoint wrappers
cat > "${STAGE_DIR}/usr/bin/tyni-gui" <<'PY'
#!/usr/bin/python3
import sys

APP_PY = "/usr/share/tyni-gui/python"
if APP_PY not in sys.path:
    sys.path.insert(0, APP_PY)

from tyni_gui.__main__ import main

raise SystemExit(main())
PY
chmod 0755 "${STAGE_DIR}/usr/bin/tyni-gui"

cat > "${STAGE_DIR}/usr/bin/tyni-ibus-engine" <<'PY'
#!/usr/bin/python3
import sys

APP_PY = "/usr/share/tyni-gui/python"
if APP_PY not in sys.path:
    sys.path.insert(0, APP_PY)

from tyni_gui.insertion.ibus_engine import main

raise SystemExit(main())
PY
chmod 0755 "${STAGE_DIR}/usr/bin/tyni-ibus-engine"

# Optional runtime/model installer scripts
for script in install-translate.sh install-diarize.sh install-asr-models.sh; do
    install -m 0755 "${REPO_DIR}/scripts/${script}" "${STAGE_DIR}/usr/share/tyni-gui/scripts/${script}"
done

# systemd --user units
sed "s|%h/.local/bin/|/usr/bin/|g" "${REPO_DIR}/systemd/tynid.service" > "${STAGE_DIR}/usr/lib/systemd/user/tynid.service"
sed "s|%h/.local/bin/|/usr/bin/|g" "${REPO_DIR}/systemd/tyni-gui.service" > "${STAGE_DIR}/usr/lib/systemd/user/tyni-gui.service"
chmod 0644 "${STAGE_DIR}/usr/lib/systemd/user/tynid.service" "${STAGE_DIR}/usr/lib/systemd/user/tyni-gui.service"

# Desktop entry, icon, AppStream metainfo
sed "s|%h/.local/bin/|/usr/bin/|g" "${REPO_DIR}/data/io.github.tyni_gui.desktop" > "${STAGE_DIR}/usr/share/applications/io.github.tyni_gui.desktop"
chmod 0644 "${STAGE_DIR}/usr/share/applications/io.github.tyni_gui.desktop"
install -m 0644 "${REPO_DIR}/data/icons/io.github.tyni_gui.svg" "${STAGE_DIR}/usr/share/icons/hicolor/scalable/apps/io.github.tyni_gui.svg"
install -m 0644 "${REPO_DIR}/data/io.github.tyni_gui.metainfo.xml" "${STAGE_DIR}/usr/share/metainfo/io.github.tyni_gui.metainfo.xml"

if command -v desktop-file-validate >/dev/null 2>&1; then
    desktop-file-validate "${STAGE_DIR}/usr/share/applications/io.github.tyni_gui.desktop"
fi
if command -v appstreamcli >/dev/null 2>&1; then
    appstreamcli validate --no-net "${STAGE_DIR}/usr/share/metainfo/io.github.tyni_gui.metainfo.xml"
fi

# Documentation, copyright, changelog
install -m 0644 "${REPO_DIR}/README.md" "${STAGE_DIR}/usr/share/doc/${PKG_NAME}/README.md"
cat > "${STAGE_DIR}/usr/share/doc/${PKG_NAME}/copyright" <<'COPYRIGHT'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: tyni-gui
Source: https://github.com/dkaraush/tinyasr

Files: *
Copyright: 2026 tyni-gui Contributors
License: GPL-3+

License: GPL-3+
 This program is free software: you can redistribute it and/or modify
 it under the terms of the GNU General Public License as published by
 the Free Software Foundation, either version 3 of the License, or
 (at your option) any later version.
 .
 On Debian systems, the complete text of the GNU General
 Public License version 3 can be found in `/usr/share/common-licenses/GPL-3'.
COPYRIGHT
chmod 0644 "${STAGE_DIR}/usr/share/doc/${PKG_NAME}/copyright"

cat > "${STAGE_DIR}/usr/share/doc/${PKG_NAME}/changelog.Debian" <<CHANGELOG
${PKG_NAME} (${VERSION}-1) noble; urgency=medium

  * Initial Debian/Ubuntu package release.

 -- tyni-gui Contributors <tyni-gui@localhost>  $(LC_ALL=C date -R)
CHANGELOG
gzip -9 -n "${STAGE_DIR}/usr/share/doc/${PKG_NAME}/changelog.Debian"
chmod 0644 "${STAGE_DIR}/usr/share/doc/${PKG_NAME}/changelog.Debian.gz"

# Package size (KiB)
INSTALLED_SIZE="$(du -sk --exclude=DEBIAN "${STAGE_DIR}" | awk '{print $1}')"

# DEBIAN metadata
cat > "${STAGE_DIR}/DEBIAN/control" <<CONTROL
Package: ${PKG_NAME}
Version: ${VERSION}-1
Section: sound
Priority: optional
Architecture: ${ARCH}
Installed-Size: ${INSTALLED_SIZE}
Maintainer: tyni-gui Contributors <tyni-gui@localhost>
Homepage: https://github.com/dkaraush/tinyasr
Depends: libc6, libgcc-s1, python3 (>= 3.11), python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1, gir1.2-soup-3.0, gir1.2-ibus-1.0, python3-requests, python3-numpy, pipewire-bin, wireplumber, wl-clipboard, libnotify-bin, gstreamer1.0-tools, gstreamer1.0-plugins-base, gstreamer1.0-plugins-good, gstreamer1.0-plugins-bad
Recommends: ffmpeg | gstreamer1.0-libav, xclip
Description: Local voice dictation, live subtitles, and offline transcription
 Lightweight speech-to-text desktop suite for Ubuntu GNOME on Wayland
 powered by quantized INT4 Zipformer2 models (tinyasr). Includes Popup
 and IBus Instant dictation, floating Live Subtitles over PipeWire,
 offline file transcription queue with TXT/SRT/VTT/JSON export, optional
 offline auto-translation, speaker diarization, hybrid CPU ASR models,
 LLM text polishing, and an OpenAI-compatible HTTP/WebSocket daemon (tynid).
CONTROL
chmod 0644 "${STAGE_DIR}/DEBIAN/control"

cat > "${STAGE_DIR}/DEBIAN/postinst" <<'POSTINST'
#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
    if command -v python3 >/dev/null 2>&1; then
        python3 -m compileall -q /usr/share/tyni-gui/python || true
    fi
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database -q /usr/share/applications || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
    fi
    echo "tyni-gui installed. Download tinyasr models and enable user services with:"
    echo "  tyni models download"
    echo "  systemctl --user daemon-reload"
    echo "  systemctl --user enable --now tynid.service tyni-gui.service"
fi
exit 0
POSTINST
chmod 0755 "${STAGE_DIR}/DEBIAN/postinst"

cat > "${STAGE_DIR}/DEBIAN/postrm" <<'POSTRM'
#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    find /usr/share/tyni-gui/python -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database -q /usr/share/applications || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
    fi
fi
exit 0
POSTRM
chmod 0755 "${STAGE_DIR}/DEBIAN/postrm"

# Generate DEBIAN/md5sums
(
    cd "${STAGE_DIR}"
    find . -type f ! -path "./DEBIAN/*" | sort | sed 's|^\./||' | xargs md5sum
) > "${STAGE_DIR}/DEBIAN/md5sums"
chmod 0644 "${STAGE_DIR}/DEBIAN/md5sums"

# Ensure all directories have clean 0755 permissions (never 0700 or 0777 in a .deb)
find "${STAGE_DIR}" -type d -exec chmod 0755 {} +

mkdir -p "${OUT_DIR}"
dpkg-deb --root-owner-group --build "${STAGE_DIR}" "${OUT_DEB}"
echo "Built package: ${OUT_DEB}"
