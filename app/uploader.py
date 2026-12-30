from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional

from app.config import Settings
from app.translator import BiliMetadata

logger = logging.getLogger(__name__)

BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SUBMIT_MODES = ("web", "b-cut-android", "app")

AUTH_ERROR_KEYWORDS = (
    "-101",
    "auth_expired",
    "账号未登录",
    "未登录",
    "token",
    "cookie",
    "expired",
    "401",
    "请先登录",
)

RATE_LIMIT_KEYWORDS = (
    "21566",
    "21001",
    "投稿过于频繁",
    "提交过于频繁",
    "操作过于频繁",
    "too frequent",
)


class BiliUploadError(RuntimeError):
    """Generic Bilibili upload error."""


class BiliAuthExpiredError(BiliUploadError):
    """Bilibili login credentials are missing or expired."""


class BiliRateLimitError(BiliUploadError):
    """Bilibili rejected submission due to rate limiting / risk control (e.g. 21566)."""


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from subprocess output."""
    return ANSI_RE.sub("", text or "")


def is_rate_limit_error(output: str) -> bool:
    low = strip_ansi(output).lower()
    return any(kw in low for kw in RATE_LIMIT_KEYWORDS)


def get_submit_fallback_chain(primary: str) -> list[str]:
    """Return ordered unique submit modes starting with primary."""
    cleaned = (primary or "").strip()
    chain: list[str] = []
    if cleaned:
        chain.append(cleaned)
    for mode in SUBMIT_MODES:
        if mode not in chain:
            chain.append(mode)
    return chain


@dataclass(frozen=True)
class UploadResult:
    bvid: str
    raw_output: str

    @property
    def url(self) -> str:
        return f"https://www.bilibili.com/video/{self.bvid}"


def build_biliup_command(
    video_paths: list[Path],
    metadata: BiliMetadata,
    cover_path: Optional[Path],
    settings: Settings,
    submit: Optional[str] = None,
) -> list[str]:
    """Construct argv list for `biliup` CLI upload (no shell)."""
    cmd = ["biliup", "--yes", "-u", str(settings.bili_cookies_path)]
    if settings.proxy_url:
        cmd.extend(["-p", settings.proxy_url])
    cmd.append("upload")
    submit_mode = (submit if submit is not None else settings.bili_submit).strip()
    if submit_mode:
        cmd.extend(["--submit", submit_mode])
    if settings.bili_line:
        cmd.extend(["--line", settings.bili_line])
    cmd.extend(
        [
            "--limit",
            str(settings.bili_limit),
            "--copyright",
            "2",
            "--source",
            metadata.source_url,
            "--tid",
            str(metadata.tid),
            "--title",
            metadata.title,
            "--desc",
            metadata.desc,
            "--tag",
            ",".join(metadata.tags),
        ]
    )
    if cover_path and cover_path.exists():
        cmd.extend(["--cover", str(cover_path)])
    cmd.extend(str(p) for p in video_paths)
    return cmd


async def upload_videos(
    video_paths: list[Path],
    metadata: BiliMetadata,
    cover_path: Optional[Path],
    settings: Settings,
    on_status: Optional[Callable[[str], Awaitable[None]]] = None,
) -> UploadResult:
    """Upload one or more MP4 files via biliup-rs with automatic submit-mode fallback on 21566."""
    if not settings.bili_cookies_path.exists():
        raise BiliAuthExpiredError("尚未登录 B站（缺少 cookies.json），请先发送 /login 扫码登录。")

    if not video_paths:
        raise BiliUploadError("没有可上传的视频文件")

    chain = get_submit_fallback_chain(settings.bili_submit)
    last_rate_err = ""

    for idx, mode in enumerate(chain):
        cmd = build_biliup_command(video_paths, metadata, cover_path, settings, submit=mode)
        logger.info(
            "Executing biliup upload: %d video(s), submit=%s, tid=%d, title=%s",
            len(video_paths),
            mode,
            metadata.tid,
            metadata.title,
        )

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        raw_output = (
            stdout.decode("utf-8", "replace") + "\n" + stderr.decode("utf-8", "replace")
        ).strip()
        clean_output = strip_ansi(raw_output)

        if proc.returncode == 0:
            match = BVID_RE.search(clean_output)
            bvid = match.group(1) if match else ""
            if not bvid:
                logger.warning("biliup exited 0 but BV ID not found in output: %s", clean_output[-500:])
            return UploadResult(bvid=bvid, raw_output=clean_output)

        low = clean_output.lower()
        tail = clean_output[-600:] if clean_output else f"退出码 {proc.returncode}"
        if any(kw in low for kw in AUTH_ERROR_KEYWORDS):
            raise BiliAuthExpiredError(f"B站登录态可能已失效：{tail}")

        if is_rate_limit_error(clean_output):
            last_rate_err = tail
            if idx + 1 < len(chain):
                next_mode = chain[idx + 1]
                logger.warning(
                    "biliup submit=%s hit rate limit (21566); falling back to submit=%s",
                    mode,
                    next_mode,
                )
                if on_status is not None:
                    await on_status(
                        f"⚠️ 接口 <code>{mode}</code> 触发频控（21566），正在切换至 <code>{next_mode}</code> 重试..."
                    )
                await asyncio.sleep(3)
                continue
            raise BiliRateLimitError(f"B站投稿过于频繁（21566），已尝试所有提交接口（{', '.join(chain)}）：{tail}")

        raise BiliUploadError(f"biliup 上传失败：{tail}")

    raise BiliRateLimitError(f"B站投稿过于频繁（21566）：{last_rate_err}")
