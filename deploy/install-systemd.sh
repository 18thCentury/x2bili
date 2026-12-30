#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${PROJECT_DIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
UNIT_SRC="${PROJECT_DIR}/deploy/systemd"

chmod +x "${PROJECT_DIR}/scripts/update.sh" "${PROJECT_DIR}/scripts/deploy.sh"

# Install updater and forced-command deploy entrypoints under /usr/local/bin so SELinux assigns bin_t
install -m 0755 "${PROJECT_DIR}/scripts/update.sh" /usr/local/bin/x2bili-update
sed "s|__PROJECT_DIR__|${PROJECT_DIR}|g" "${PROJECT_DIR}/scripts/deploy.sh" > /usr/local/bin/x2bili-deploy
chmod 0755 /usr/local/bin/x2bili-deploy
restorecon -v /usr/local/bin/x2bili-update /usr/local/bin/x2bili-deploy 2>/dev/null || true

render_unit() {
    local name="$1"
    sed "s|__PROJECT_DIR__|${PROJECT_DIR}|g" "${UNIT_SRC}/${name}" > "/etc/systemd/system/${name}"
    chmod 0644 "/etc/systemd/system/${name}"
}

render_unit x2bili-update.service
render_unit x2bili-update-scheduled.service
render_unit x2bili-update.timer
render_unit x2bili-update.path

systemctl daemon-reload
systemctl reset-failed x2bili-update.service x2bili-update.path 2>/dev/null || true
systemctl enable --now x2bili-update.timer
systemctl enable --now x2bili-update.path

echo "Installed and enabled x2bili-update.timer and x2bili-update.path (PROJECT_DIR=${PROJECT_DIR})"
systemctl is-active x2bili-update.timer x2bili-update.path
systemctl list-timers --no-pager x2bili-update.timer
