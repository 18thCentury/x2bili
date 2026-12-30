# x2bili — X (Twitter) 视频自动下载并上传到 B站 Telegram Bot

通过私聊 Telegram Bot 发送 X / Twitter 视频链接，全自动完成：
1. 抓取推文文本与最高画质视频/GIF（支持多视频合并为 B站多 P、引用推文自动回溯抓取、可选 `x_cookies.txt`）
2. `ffprobe`/`ffmpeg` 兼容检测（无音轨 GIF 或非兼容编码自动补静音 AAC 音轨/转码）
3. Google Gemini API 翻译原推文本并自动生成中文标题、分区 `tid` 与标签（内置免费 Google Translate 兜底）
4. `biliup-rs` 以【转载】方式自动发布到 B站（默认 `--submit web`，遇到 `21566` 自动按 `web → b-cut-android → app` 切换回退并退避重试）

## 快速开始

1. 复制并编辑 `.env`：
   ```bash
   cp .env.example .env
   ```
   必填项：
   - `TELEGRAM_BOT_TOKEN`：向 `@BotFather` 申请
   - `ALLOWED_USER_IDS`：你的 Telegram 数字 ID（多个用逗号分隔）
   - `GEMINI_API_KEY`：在 Google AI Studio 获取（推荐 `gemini-3.5-flash-lite`）
2. 启动服务：
   ```bash
   docker compose up -d --build
   ```
3. 在 Telegram 私聊你的 Bot 发送 `/login`，用 B站 App 扫码完成登录。

## 常用指令

- `/login` — 弹出 B站 TV 端登录二维码扫码登录（自动保存并定期续期 `cookies.json`）
- `/status` — 查看 B站登录态、X Cookie、Gemini 与队列状态
- `/history` — 查看最近 10 条投稿记录
- `/failed` — 查看尚未补传成功的失败记录
- `/retry` — 一键重试所有未解决的失败记录
- `/version` — 查看各模块当前版本与上游最新版本对比
- `/update` — 快速升级 `biliup-rs`、`yt-dlp`、`aiogram`、`google-genai` 等功能模块（先构建候选镜像并运行 `pytest`，通过后自动切换）
- `/update full` — 完整无缓存重建（额外更新 Debian 基础镜像与 `ffmpeg`）
- 直接发送 `cookies.json` — 手动导入 B站登录态
- 直接发送 `x_cookies.txt` — 更新 X 登录 Cookie（用于年龄限制/敏感推文）

## 宿主机自动更新（systemd）

项目通过宿主机 `systemd` 实现自动更新与 Telegram 按需触发更新（无需向容器暴露 Docker Socket）：
- **每周定时全量更新**：`x2bili-update.timer`（每周日 04:00 自动执行 `x2bili-update --scheduled`）
- **Telegram 按需更新**：`x2bili-update.path` 监听 `data/.update_requested` 触发 `x2bili-update`

安装并启用（会自动渲染当前项目路径并将脚本安装至 `/usr/local/bin` 以兼容 SELinux）：
```bash
sudo <PROJECT_DIR>/deploy/install-systemd.sh
```

查看更新日志与计划任务：
```bash
journalctl -u x2bili-update.service -u x2bili-update-scheduled.service -n 50 --no-pager
systemctl list-timers x2bili-update.timer
```

## CI/CD 与最小权限部署密钥

GitHub Actions 工作流（`.github/workflows/ci-cd.yml`）包含：
1. **Gitleaks** 密钥防泄漏扫描
2. **Ruff** 静态检查 + **pytest** 单元测试与覆盖率门禁（`>= 80%`）
3. **Docker** 镜像构建与容器内冒烟测试
4. **受限 SSH 自动部署**（仅在推送 `main` 或手动 `workflow_dispatch` 且前三项全部通过后执行）

### 服务器部署密钥配置

生成专用无密码 `ed25519` 部署密钥（切勿复用个人管理员私钥），并在服务器 `~/.ssh/authorized_keys` 中绑定 Forced Command：
```text
restrict,command="/usr/local/bin/x2bili-deploy" ssh-ed25519 <CI_PUBLIC_KEY> github-actions-x2bili
```
即使私钥泄露，也无法打开 Shell 或读取 `.env`，只能触发固定脚本 `git pull --ff-only && x2bili-update --ci`。

在 GitHub 仓库 **Settings → Secrets and variables → Actions** 中配置以下 4 个 Secrets：
- `SSH_HOST`：服务器域名或 IP
- `SSH_USER`：SSH 用户名
- `SSH_PRIVATE_KEY`：专用 CI 部署私钥内容
- `SSH_KNOWN_HOSTS`：`ssh-keyscan -t ed25519 <SSH_HOST>` 的输出

## 本地开发与测试

```bash
pip install -r requirements-dev.txt
ruff check app tests
python -m pytest --cov=app --cov-report=term-missing --cov-fail-under=80
```

如需在本地代理环境下构建 Docker 测试镜像：
```bash
docker build \
  --network=host \
  --build-arg HTTP_PROXY=<YOUR_PROXY> \
  --build-arg HTTPS_PROXY=<YOUR_PROXY> \
  -t x2bili-test .
docker run --rm x2bili-test python -m pytest -v
```
