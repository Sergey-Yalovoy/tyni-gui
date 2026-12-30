#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"
SYSTEMD_DIR="${HOME}/.config/systemd/user"

mkdir -p "${BIN_DIR}" "${APP_DIR}" "${ICON_DIR}" "${SYSTEMD_DIR}"

if [[ ! -x "${REPO_DIR}/target/release/tynid" || ! -x "${REPO_DIR}/target/release/tyni" ]]; then
    echo "Release binaries not found in target/release/. Build with: cargo build --release" >&2
    exit 1
fi

ln -sf "${REPO_DIR}/target/release/tynid" "${BIN_DIR}/tynid"
ln -sf "${REPO_DIR}/target/release/tyni" "${BIN_DIR}/tyni"

cat > "${BIN_DIR}/tyni-gui" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="${REPO_DIR}/python\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m tyni_gui "\$@"
EOF
chmod +x "${BIN_DIR}/tyni-gui"

cat > "${BIN_DIR}/tyni-ibus-engine" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="${REPO_DIR}/python\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m tyni_gui.insertion.ibus_engine "\$@"
EOF
chmod +x "${BIN_DIR}/tyni-ibus-engine"

sed "s|%h|${HOME}|g" "${REPO_DIR}/data/io.github.tyni_gui.desktop" > "${APP_DIR}/io.github.tyni_gui.desktop"
cp "${REPO_DIR}/data/icons/io.github.tyni_gui.svg" "${ICON_DIR}/io.github.tyni_gui.svg"
cp "${REPO_DIR}/systemd/tynid.service" "${SYSTEMD_DIR}/tynid.service"
cp "${REPO_DIR}/systemd/tyni-gui.service" "${SYSTEMD_DIR}/tyni-gui.service"

echo "Installed tyni-gui locally into ${BIN_DIR}, ${APP_DIR}, ${SYSTEMD_DIR}"
echo "To enable autostart:"
echo "  systemctl --user daemon-reload"
echo "  systemctl --user enable --now tynid.service tyni-gui.service"
