from __future__ import annotations

import asyncio
import html
import importlib.metadata
import json
import os
import platform
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx

TRIGGER_FILENAME = ".update_requested"
IN_PROGRESS_FILENAME = ".update_in_progress"
STALE_LOCK_SECONDS = 30 * 60

BILIUP_RELEASE_URL = "https://api.github.com/repos/biliup/biliup/releases/latest"
PYPI_PACKAGES = ("yt-dlp", "aiogram", "google-genai")


class UpdateAlreadyRunningError(RuntimeError):
    """An update job is already running on the host."""


def _normalize_version(v: str | None) -> str:
    if not v:
        return ""
    s = v.strip()
    s = re.sub(r"^biliup-cli\s+", "", s, flags=re.IGNORECASE)
    if s.lower().startswith("v") and len(s) > 1 and s[1].isdigit():
        s = s[1:]
    return s.strip()


def _parse_version_tuple(v: str) -> Optional[tuple[int, ...]]:
    norm = _normalize_version(v)
    if not norm:
        return None
    parts = re.findall(r"\d+", norm.split("-")[0].split("+")[0])
    if not parts:
        return None
    return tuple(int(p) for p in parts[:4])


def _is_newer(latest: str | None, current: str | None) -> bool:
    if not latest or not current or current == "unknown":
        return False
    lt = _parse_version_tuple(latest)
    ct = _parse_version_tuple(current)
    if lt is not None and ct is not None:
        max_len = max(len(lt), len(ct))
        lt_pad = lt + (0,) * (max_len - len(lt))
        ct_pad = ct + (0,) * (max_len - len(ct))
        return lt_pad > ct_pad
    return _normalize_version(latest) != _normalize_version(current)


async def _cmd_first_line(cmd: list[str]) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        text = (stdout or stderr).decode("utf-8", "replace").strip()
        return text.splitlines()[0].strip() if text else "unknown"
    except Exception:
        return "unknown"


async def get_local_versions() -> dict[str, str]:
    """Collect versions of all major runtime modules inside the container."""
    biliup_raw, ytdlp_raw, ffmpeg_raw = await asyncio.gather(
        _cmd_first_line(["biliup", "--version"]),
        _cmd_first_line(["yt-dlp", "--version"]),
        _cmd_first_line(["ffmpeg", "-version"]),
    )
    ffmpeg_ver = ffmpeg_raw
    m = re.search(r"ffmpeg version\s+([^\s]+)", ffmpeg_raw)
    if m:
        ffmpeg_ver = m.group(1)

    def _pkg(name: str) -> str:
        try:
            return importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            return "unknown"

    return {
        "biliup": _normalize_version(biliup_raw) or "unknown",
        "yt-dlp": ytdlp_raw or _pkg("yt-dlp"),
        "ffmpeg": ffmpeg_ver or "unknown",
        "aiogram": _pkg("aiogram"),
        "google-genai": _pkg("google-genai"),
        "httpx": _pkg("httpx"),
        "python": platform.python_version(),
        "build_time": os.getenv("X2BILI_BUILD_TIME", "unknown"),
    }


async def _fetch_biliup_latest(client: httpx.AsyncClient) -> Optional[str]:
    try:
        resp = await client.get(
            BILIUP_RELEASE_URL,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "x2bili-updater"},
        )
        if resp.status_code != 200:
            return None
        tag = str(resp.json().get("tag_name") or "").strip()
        return tag or None
    except Exception:
        return None


async def _fetch_pypi_latest(client: httpx.AsyncClient, package: str) -> Optional[str]:
    try:
        resp = await client.get(f"https://pypi.org/pypi/{package}/json")
        if resp.status_code != 200:
            return None
        ver = str(resp.json().get("info", {}).get("version") or "").strip()
        return ver or None
    except Exception:
        return None


async def check_upstream_versions(proxy: str | None = None) -> dict[str, str | None]:
    """Query latest upstream versions concurrently (failures return None per package)."""
    async with httpx.AsyncClient(proxy=proxy, timeout=10.0) as client:
        tasks = [_fetch_biliup_latest(client)] + [
            _fetch_pypi_latest(client, pkg) for pkg in PYPI_PACKAGES
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

    names = ("biliup",) + PYPI_PACKAGES
    upstream: dict[str, str | None] = {}
    for name, res in zip(names, results):
        upstream[name] = res if isinstance(res, str) else None
    return upstream


def format_version_report(local: dict[str, str], upstream: dict[str, str | None]) -> str:
    """Format an HTML Telegram report comparing local and latest upstream versions."""
    lines = ["<b>📦 当前模块版本</b>\n"]
    has_update = False

    checked_keys = ("biliup", "yt-dlp", "aiogram", "google-genai")
    for key in checked_keys:
        cur = local.get(key, "unknown")
        lat = upstream.get(key)
        if lat and _is_newer(lat, cur):
            has_update = True
            lines.append(
                f"• <b>{html.escape(key)}</b>: <code>{html.escape(cur)}</code> → "
                f"<b>{html.escape(_normalize_version(lat))}</b> ⬆️"
            )
        elif lat:
            lines.append(
                f"• <b>{html.escape(key)}</b>: <code>{html.escape(cur)}</code> ✅"
            )
        else:
            lines.append(
                f"• <b>{html.escape(key)}</b>: <code>{html.escape(cur)}</code>（检查失败）"
            )

    for key in ("ffmpeg", "httpx", "python"):
        cur = local.get(key, "unknown")
        lines.append(f"• <b>{html.escape(key)}</b>: <code>{html.escape(cur)}</code>")

    build_time = local.get("build_time", "unknown")
    lines.append(f"\n<b>镜像构建时间：</b><code>{html.escape(build_time)}</code>")
    if has_update:
        lines.append("\n💡 检测到新版本，发送 /update 可安全升级（先测试通过再切换）。")
    else:
        lines.append("\n✅ 主要依赖均已是最新版本。")
    return "\n".join(lines)


def request_host_update(
    data_dir: Path,
    mode: str = "fast",
    chat_id: int | None = None,
) -> Path:
    """Atomically write an update request marker picked up by host systemd.path."""
    if mode not in {"fast", "full"}:
        mode = "fast"

    data_dir.mkdir(parents=True, exist_ok=True)
    in_progress = data_dir / IN_PROGRESS_FILENAME
    if in_progress.exists():
        age = time.time() - in_progress.stat().st_mtime
        if age < STALE_LOCK_SECONDS:
            raise UpdateAlreadyRunningError("当前已有更新任务正在执行，请等待完成后再试。")

    payload = {
        "mode": mode,
        "chat_id": chat_id,
        "requested_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    target = data_dir / TRIGGER_FILENAME
    tmp = data_dir / f"{TRIGGER_FILENAME}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)
    return target
