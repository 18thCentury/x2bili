from __future__ import annotations

import asyncio
import html
import logging
import shutil
import time
import uuid
from dataclasses import dataclass
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bili_auth import renew_cookies
from app.config import Settings
from app.db import Database
from app.media import normalize_video_for_bilibili
from app.partitions import get_partition_name
from app.translator import generate_bili_metadata
from app.twitter import TweetRef, download_tweet_media, fetch_tweet_metadata
from app.uploader import (
    BiliAuthExpiredError,
    BiliRateLimitError,
    strip_ansi,
    upload_videos,
)

logger = logging.getLogger(__name__)


@dataclass
class UploadJob:
    job_id: int
    ref: TweetRef
    chat_id: int
    status_message_id: int
    force: bool = False


async def _safe_edit(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.warning("Failed to edit status message: %s", exc)
    except Exception as exc:
        logger.warning("Unexpected error editing status message: %s", exc)


def _retry_keyboard(tweet_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔄 重试",
                    callback_data=f"retry:{tweet_id}",
                )
            ]
        ]
    )


class UploadTaskQueue:
    def __init__(self, bot: Bot, db: Database, settings: Settings) -> None:
        self.bot = bot
        self.db = db
        self.settings = settings
        self.queue: asyncio.Queue[UploadJob] = asyncio.Queue()
        self.current_job: Optional[UploadJob] = None
        self.total_processed: int = 0
        self._last_upload_ts: Optional[float] = None
        self._active_tweet_ids: set[str] = set()
        self._worker_task: Optional[asyncio.Task] = None
        self._renew_task: Optional[asyncio.Task] = None

    @property
    def queue_size(self) -> int:
        return self.queue.qsize()

    def is_tweet_active(self, tweet_id: str) -> bool:
        return tweet_id in self._active_tweet_ids

    def start(self) -> None:
        if self._worker_task is None:
            self._worker_task = asyncio.create_task(self._worker_loop(), name="x2bili-worker")
        if self._renew_task is None:
            self._renew_task = asyncio.create_task(self._renew_loop(), name="x2bili-renew")

    async def stop(self) -> None:
        for task in (self._worker_task, self._renew_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._worker_task = None
        self._renew_task = None

    async def enqueue(self, job: UploadJob) -> int:
        self._active_tweet_ids.add(job.ref.tweet_id)
        await self.queue.put(job)
        return self.queue.qsize() + (1 if self.current_job else 0)

    async def _worker_loop(self) -> None:
        logger.info("Serial upload worker started.")
        while True:
            job = await self.queue.get()
            self.current_job = job
            try:
                await self._process_job(job)
            except Exception as exc:
                logger.exception("Unhandled error in worker job %s: %s", job.job_id, exc)
            finally:
                self._active_tweet_ids.discard(job.ref.tweet_id)
                self.current_job = None
                self.total_processed += 1
                self.queue.task_done()

    async def _enforce_cooldown(self, job: UploadJob) -> None:
        min_interval = max(0, self.settings.bili_min_interval_seconds)
        if min_interval <= 0 or self._last_upload_ts is None:
            return
        elapsed = time.monotonic() - self._last_upload_ts
        if elapsed < min_interval:
            wait_secs = int(min_interval - elapsed) + 1
            await _safe_edit(
                self.bot,
                job.chat_id,
                job.status_message_id,
                f"⏳ 距离上次投稿不足 {min_interval} 秒，等待冷却 {wait_secs} 秒后再提交...",
            )
            await asyncio.sleep(wait_secs)

    async def _process_job(self, job: UploadJob) -> None:
        work_dir = self.settings.tmp_dir / f"{job.ref.tweet_id}_{uuid.uuid4().hex[:8]}"
        url_esc = html.escape(job.ref.canonical_url)

        try:
            await self.db.update_job(job.job_id, status="downloading")
            await _safe_edit(
                self.bot,
                job.chat_id,
                job.status_message_id,
                f"⏳ <b>[1/4]</b> 正在抓取推文与视频...\n{url_esc}",
            )

            tweet = await fetch_tweet_metadata(
                job.ref,
                proxy=self.settings.proxy_url,
                x_cookies_path=self.settings.x_cookies_path,
            )
            await self.db.update_job(
                job.job_id,
                author=f"{tweet.author_name} (@{tweet.handle})",
                tweet_url=tweet.canonical_url,
            )

            raw_videos, cover_path = await download_tweet_media(
                tweet,
                work_dir=work_dir,
                x_cookies_path=self.settings.x_cookies_path,
                proxy=self.settings.proxy_url,
            )

            # [2/4] Video compatibility normalization
            await _safe_edit(
                self.bot,
                job.chat_id,
                job.status_message_id,
                f"🎬 <b>[2/4]</b> 已下载 {len(raw_videos)} 个视频，正在检测兼容格式...",
            )
            ready_videos = []
            for idx, raw_path in enumerate(raw_videos, start=1):
                out_path = work_dir / f"ready_{idx:02d}.mp4"
                ready_videos.append(await normalize_video_for_bilibili(raw_path, out_path))

            # [3/4] Gemini translation & metadata
            await self.db.update_job(job.job_id, status="translating")
            await _safe_edit(
                self.bot,
                job.chat_id,
                job.status_message_id,
                "🤖 <b>[3/4]</b> 正在调用 Gemini 翻译并生成标题/分区/标签...",
            )
            metadata = await generate_bili_metadata(tweet, self.settings)
            await self.db.update_job(job.job_id, title=metadata.title)

            # [4/4] Cooldown + Upload & publish with fallback & rate-limit backoff retries
            await self._enforce_cooldown(job)
            await self.db.update_job(job.job_id, status="uploading")
            p_info = f"（共 {len(ready_videos)}P）" if len(ready_videos) > 1 else ""
            await _safe_edit(
                self.bot,
                job.chat_id,
                job.status_message_id,
                f"📤 <b>[4/4]</b> 正在上传并发布到 B站{p_info}...\n"
                f"标题：{html.escape(metadata.title)}\n"
                f"分区：{html.escape(get_partition_name(metadata.tid))}",
            )

            async def _on_upload_status(msg: str) -> None:
                await _safe_edit(
                    self.bot,
                    job.chat_id,
                    job.status_message_id,
                    f"📤 <b>[4/4]</b> 正在上传并发布到 B站{p_info}...\n"
                    f"标题：{html.escape(metadata.title)}\n"
                    f"{msg}",
                )

            max_retries = max(0, self.settings.bili_max_retries)
            result = None
            for attempt in range(max_retries + 1):
                try:
                    result = await upload_videos(
                        ready_videos,
                        metadata,
                        cover_path,
                        self.settings,
                        on_status=_on_upload_status,
                    )
                    break
                except BiliRateLimitError:
                    if attempt >= max_retries:
                        raise
                    backoff = 60 * (attempt + 1)
                    await _safe_edit(
                        self.bot,
                        job.chat_id,
                        job.status_message_id,
                        f"⏳ <b>[4/4]</b> B站返回频控（21566），将在 {backoff} 秒后进行第 "
                        f"{attempt + 1}/{max_retries} 次重试...\n"
                        f"标题：{html.escape(metadata.title)}",
                    )
                    await asyncio.sleep(backoff)
                finally:
                    self._last_upload_ts = time.monotonic()

            assert result is not None
            await self.db.update_job(job.job_id, status="success", bvid=result.bvid or None)

            tags_str = ", ".join(metadata.tags)
            quote_note = "\n📎 <i>原推无视频，已自动抓取被引用推文的视频。</i>" if tweet.used_quote_media else ""
            bvid_line = (
                f'🔗 <a href="{result.url}">{result.bvid}</a>'
                if result.bvid
                else "🔗 上传已提交成功（未在输出中解析到 BV 号，请前往创作中心查看）"
            )
            await _safe_edit(
                self.bot,
                job.chat_id,
                job.status_message_id,
                f"✅ <b>发布成功！</b>{quote_note}\n\n"
                f"<b>标题：</b>{html.escape(metadata.title)}\n"
                f"<b>分区：</b>{html.escape(get_partition_name(metadata.tid))}\n"
                f"<b>标签：</b>{html.escape(tags_str)}\n"
                f"<b>分P：</b>{len(ready_videos)}P\n"
                f"{bvid_line}",
            )

        except BiliAuthExpiredError as exc:
            clean_err = strip_ansi(str(exc))
            await self.db.update_job(job.job_id, status="failed", error_message=clean_err)
            await _safe_edit(
                self.bot,
                job.chat_id,
                job.status_message_id,
                f"🔐 <b>B站登录态失效或缺失</b>\n\n"
                f"<code>{html.escape(clean_err[:500])}</code>\n\n"
                f"请发送 /login 重新扫码登录（或上传有效的 cookies.json）。",
                reply_markup=_retry_keyboard(job.ref.tweet_id),
            )
        except Exception as exc:
            clean_err = strip_ansi(str(exc))
            logger.exception("Job %s failed: %s", job.job_id, clean_err)
            await self.db.update_job(job.job_id, status="failed", error_message=clean_err)
            await _safe_edit(
                self.bot,
                job.chat_id,
                job.status_message_id,
                f"❌ <b>处理失败</b>\n"
                f"链接：{url_esc}\n"
                f"原因：<code>{html.escape(clean_err[:500])}</code>",
                reply_markup=_retry_keyboard(job.ref.tweet_id),
            )
        finally:
            if work_dir.exists():
                shutil.rmtree(work_dir, ignore_errors=True)

    async def _renew_loop(self) -> None:
        interval = max(1, self.settings.bili_cookie_renew_hours) * 3600
        while True:
            await asyncio.sleep(interval)
            if not self.settings.bili_cookies_path.exists():
                continue
            ok, msg = await renew_cookies(self.settings.bili_cookies_path, proxy=self.settings.proxy_url)
            if not ok:
                logger.warning("Scheduled cookie renewal failed: %s", msg)
                alert = (
                    "⚠️ <b>B站登录态自动续期失败</b>\n\n"
                    f"<code>{html.escape(strip_ansi(msg)[:400])}</code>\n\n"
                    "请发送 /login 重新扫码登录以免影响后续自动投稿。"
                )
                for uid in self.settings.allowed_user_ids:
                    try:
                        await self.bot.send_message(uid, alert, parse_mode="HTML")
                    except Exception as exc:
                        logger.warning("Failed to send renew alert to %s: %s", uid, exc)
