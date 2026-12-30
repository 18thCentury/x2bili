#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${PROJECT_DIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
DATA_DIR="${PROJECT_DIR}/data"
TRIGGER_FILE="${DATA_DIR}/.update_requested"
IN_PROGRESS_FILE="${DATA_DIR}/.update_in_progress"
LOCK_FILE="/tmp/x2bili-update.lock"
LATEST_IMAGE="x2bili-x2bili:latest"
CANDIDATE_IMAGE="x2bili-x2bili:candidate"
DEFAULT_BILIUP_VERSION="v1.5.1"

MODE="fast"
CHAT_ID=""
TRIGGER_SOURCE="manual"

if [[ "${1:-}" == "--scheduled" ]]; then
    MODE="full"
    TRIGGER_SOURCE="scheduled"
elif [[ "${1:-}" == "--ci" ]]; then
    MODE="fast"
    TRIGGER_SOURCE="github-actions"
fi

exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
    echo "[$(date -Is)] Another x2bili update is already running. Exiting."
    exit 0
fi

mkdir -p "${DATA_DIR}"

if [[ -f "${TRIGGER_FILE}" ]]; then
    parsed="$(python3 -c '
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
try:
    d = json.loads(p.read_text(encoding="utf-8"))
    mode = d.get("mode", "fast")
    if mode not in ("fast", "full"):
        mode = "fast"
    chat_id = d.get("chat_id")
    print(mode)
    print("" if chat_id is None else str(chat_id))
except Exception:
    print("fast")
    print("")
' "${TRIGGER_FILE}")"
    MODE="$(echo "${parsed}" | sed -n '1p')"
    CHAT_ID="$(echo "${parsed}" | sed -n '2p')"
    TRIGGER_SOURCE="telegram"
    # Remove trigger immediately so systemd.path cannot re-trigger in a loop
    rm -f "${TRIGGER_FILE}"
fi

touch "${IN_PROGRESS_FILE}"
BUILD_LOG="$(mktemp /tmp/x2bili-build.XXXXXX.log)"
cleanup() {
    rm -f "${IN_PROGRESS_FILE}" "${BUILD_LOG}"
}
trap cleanup EXIT

cd "${PROJECT_DIR}"

# Safely read Telegram notification settings without sourcing .env
TG_CONF="$(python3 -c '
import json, pathlib
token = ""
allowed = []
p = pathlib.Path(".env")
if p.exists():
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip("\"").strip("\x27")
        if k == "TELEGRAM_BOT_TOKEN":
            token = v
        elif k == "ALLOWED_USER_IDS":
            for part in v.replace(";", ",").split(","):
                s = part.strip()
                if s.isdigit():
                    allowed.append(s)
print(json.dumps({"token": token, "allowed": allowed}))
')"

send_tg_message() {
    local html_text="$1"
    python3 - "${TG_CONF}" "${CHAT_ID}" "${html_text}" <<'PY'
import json, sys, urllib.request, urllib.parse

conf = json.loads(sys.argv[1])
token = conf.get("token", "")
target_chat = sys.argv[2].strip()
text = sys.argv[3]
if not token:
    sys.exit(0)

chat_ids = [target_chat] if target_chat else conf.get("allowed", [])
for cid in chat_ids:
    if not cid:
        continue
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": cid,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
    except Exception as exc:
        print(f"WARN: failed to notify Telegram chat {cid}: {exc}", file=sys.stderr)
PY
}

get_versions_from_image() {
    local image="$1"
    docker run --rm --entrypoint "" "${image}" python -c '
import asyncio, json
from app.updater import get_local_versions
print(json.dumps(asyncio.run(get_local_versions())))
' 2>/dev/null || echo "{}"
}

echo "[$(date -Is)] Starting x2bili update (source=${TRIGGER_SOURCE}, mode=${MODE})"

# 1. Capture BEFORE versions from currently running image
BEFORE_JSON="{}"
if docker image inspect "${LATEST_IMAGE}" >/dev/null 2>&1; then
    BEFORE_JSON="$(get_versions_from_image "${LATEST_IMAGE}")"
fi

# 2. Optional Git pull if repository is present
GIT_NOTE=""
if [[ -d "${PROJECT_DIR}/.git" ]] && command -v git >/dev/null 2>&1; then
    echo "[$(date -Is)] Pulling latest code via git..."
    if git -c safe.directory="${PROJECT_DIR}" pull --ff-only >>"${BUILD_LOG}" 2>&1; then
        GIT_NOTE="Git 代码已同步"
    else
        echo "[$(date -Is)] WARN: git pull failed, continuing with local source" | tee -a "${BUILD_LOG}"
        GIT_NOTE="Git 拉取失败（已保留本地代码）"
    fi
fi

# 3. Query latest biliup release tag (with safe regex validation)
BILIUP_TAG="$(curl -fsSL --max-time 15 \
    -H "Accept: application/vnd.github+json" \
    -H "User-Agent: x2bili-updater" \
    "https://api.github.com/repos/biliup/biliup/releases/latest" \
    | python3 -c 'import json, sys; print(json.load(sys.stdin).get("tag_name", ""))' 2>/dev/null || true)"

if [[ ! "${BILIUP_TAG}" =~ ^v[0-9]+\.[0-9]+ ]]; then
    echo "[$(date -Is)] WARN: Could not validate latest biliup tag ('${BILIUP_TAG}'), using ${DEFAULT_BILIUP_VERSION}"
    BILIUP_TAG="${DEFAULT_BILIUP_VERSION}"
fi

EPOCH="$(date +%s)"
BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "[$(date -Is)] Building ${CANDIDATE_IMAGE} (biliup=${BILIUP_TAG}, mode=${MODE}, time=${BUILD_TIME})"

BUILD_ARGS=(
    --build-arg "BILIUP_VERSION=${BILIUP_TAG}"
    --build-arg "PIP_CACHE_BUST=${EPOCH}"
    --build-arg "BUILD_TIME=${BUILD_TIME}"
)
if [[ "${MODE}" == "full" ]]; then
    BUILD_ARGS+=(--pull --no-cache)
fi

if ! docker build "${BUILD_ARGS[@]}" -t "${CANDIDATE_IMAGE}" . >>"${BUILD_LOG}" 2>&1; then
    TAIL="$(tail -n 30 "${BUILD_LOG}" | python3 -c 'import html, sys; print(html.escape(sys.stdin.read()))')"
    echo "[$(date -Is)] ERROR: Docker build failed."
    tail -n 40 "${BUILD_LOG}"
    docker rmi "${CANDIDATE_IMAGE}" >/dev/null 2>&1 || true
    send_tg_message "❌ <b>x2bili 更新失败（镜像构建阶段）</b>
原服务未受影响，仍在正常运行。

<pre>${TAIL}</pre>"
    exit 1
fi

# 4. Pre-switch verification gate on candidate image
echo "[$(date -Is)] Verifying candidate image (tools + pytest)..."
if ! docker run --rm --entrypoint "" "${CANDIDATE_IMAGE}" \
    sh -c "biliup --version && ffmpeg -version | head -n 1 && yt-dlp --version && python -m pytest -v" \
    >>"${BUILD_LOG}" 2>&1; then
    TAIL="$(tail -n 30 "${BUILD_LOG}" | python3 -c 'import html, sys; print(html.escape(sys.stdin.read()))')"
    echo "[$(date -Is)] ERROR: Candidate verification failed."
    tail -n 40 "${BUILD_LOG}"
    docker rmi "${CANDIDATE_IMAGE}" >/dev/null 2>&1 || true
    send_tg_message "❌ <b>x2bili 更新失败（预检测试未通过）</b>
已放弃切换，原服务仍在正常运行。

<pre>${TAIL}</pre>"
    exit 1
fi

# 5. Capture AFTER versions from verified candidate
AFTER_JSON="$(get_versions_from_image "${CANDIDATE_IMAGE}")"

# 6. Atomic-style swap & restart
echo "[$(date -Is)] Swapping candidate into ${LATEST_IMAGE} and restarting..."
docker tag "${CANDIDATE_IMAGE}" "${LATEST_IMAGE}"
docker rmi "${CANDIDATE_IMAGE}" >/dev/null 2>&1 || true
docker compose up -d --no-build >>"${BUILD_LOG}" 2>&1

sleep 5
RUNNING="$(docker inspect -f '{{.State.Running}}' x2bili 2>/dev/null || echo false)"
if [[ "${RUNNING}" != "true" ]]; then
    TAIL="$(docker compose logs --tail 25 2>&1 | python3 -c 'import html, sys; print(html.escape(sys.stdin.read()))')"
    echo "[$(date -Is)] ERROR: Container failed to stay running after swap!"
    send_tg_message "❌ <b>x2bili 切换后容器未处于运行状态</b>

<pre>${TAIL}</pre>"
    exit 1
fi

# 7. Reclaim dangling layers
docker image prune -f >>"${BUILD_LOG}" 2>&1 || true

# 8. Build and send Telegram version comparison report
REPORT="$(python3 - "${BEFORE_JSON}" "${AFTER_JSON}" "${TRIGGER_SOURCE}" "${MODE}" "${BUILD_TIME}" "${GIT_NOTE}" <<'PY'
import html, json, sys

before = json.loads(sys.argv[1] or "{}")
after = json.loads(sys.argv[2] or "{}")
source, mode, build_time, git_note = sys.argv[3:7]

mode_label = "完整重建" if mode == "full" else "快速升级"
src_label = {
    "telegram": "Telegram 指令",
    "scheduled": "每周定时任务",
    "github-actions": "GitHub Actions 自动部署",
}.get(source, "手动执行")

lines = [f"✅ <b>x2bili 更新完成</b>（{src_label} · {mode_label}）\n"]
changed = 0
for key in ("biliup", "yt-dlp", "ffmpeg", "aiogram", "google-genai", "httpx", "python"):
    b = str(before.get(key, "unknown"))
    a = str(after.get(key, "unknown"))
    if b != a:
        changed += 1
        lines.append(f"• <b>{html.escape(key)}</b>: <code>{html.escape(b)}</code> → <b>{html.escape(a)}</b> ⬆️")
    else:
        lines.append(f"• <b>{html.escape(key)}</b>: <code>{html.escape(a)}</code>")

if git_note:
    lines.append(f"\n<b>Git：</b>{html.escape(git_note)}")
lines.append(f"\n<b>构建时间：</b><code>{html.escape(build_time)}</code>")
lines.append(f"<b>状态：</b>预检测试已通过，容器已重启运行（{changed} 项模块变更）。")
print("\n".join(lines))
PY
)"

echo "[$(date -Is)] Update completed successfully."
send_tg_message "${REPORT}"
