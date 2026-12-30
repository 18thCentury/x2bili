from __future__ import annotations

import asyncio
import html
import io
import logging
import os

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.bili_auth import (
    BiliLoginError,
    create_tv_qrcode,
    get_cookie_mid,
    poll_tv_qrcode,
    renew_cookies,
    validate_cookies_payload,
)
from app.config import Settings
from app.db import Database
from app.twitter import TweetRef, extract_tweet_refs
from app.updater import (
    UpdateAlreadyRunningError,
    check_upstream_versions,
    format_version_report,
    get_local_versions,
    request_host_update,
)
from app.uploader import strip_ansi
from app.worker import UploadJob, UploadTaskQueue

logger = logging.getLogger(__name__)


class AllowedUserFilter(BaseFilter):
    def __init__(self, allowed_ids: set[int]) -> None:
        self.allowed_ids = allowed_ids

    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user = event.from_user
        if user is None:
            return False
        if not self.allowed_ids:
            logger.warning("ALLOWED_USER_IDS is empty; denying user %s", user.id)
            return False
        if user.id not in self.allowed_ids:
            logger.info("Denied unauthorized user %s", user.id)
            return False
        return True


def create_router(settings: Settings, db: Database, queue: UploadTaskQueue) -> Router:
    router = Router()
    auth_filter = AllowedUserFilter(settings.allowed_user_ids)
    router.message.filter(auth_filter)
    router.callback_query.filter(auth_filter)

    login_lock = asyncio.Lock()

    @router.message(Command("start", "help"))
    async def cmd_start(message: Message) -> None:
        text = (
            "<b>X (Twitter) → Bilibili 自动搬运助手</b>\n\n"
            "直接发送任意包含 X / Twitter 链接的消息（可附带分享文案或一次多条链接），"
            "我将自动：\n"
            "1️⃣ 下载视频/GIF（支持多P、引用推文）\n"
            "2️⃣ 检测并修复兼容格式（无音轨自动补静音）\n"
            "3️⃣ 调用 Gemini 翻译并生成标题、分区、标签\n"
            "4️⃣ 以【转载】方式自动发布到 B站并返回 BV 号\n\n"
            "<b>常用命令：</b>\n"
            "/login — 扫码登录 B站账号\n"
            "/status — 查看登录态与队列状态\n"
            "/history — 查看最近 10 条投稿记录\n"
            "/failed — 查看尚未补传成功的失败记录\n"
            "/retry — 一键重试所有未解决的失败记录\n"
            "/version — 查看各模块版本与上游更新\n"
            "/update — 快速更新各模块（biliup/yt-dlp/Python依赖）\n"
            "/update full — 完整重建（额外更新基础镜像与 ffmpeg）\n\n"
            "<b>凭证更新：</b>\n"
            "• 直接发送 <code>cookies.json</code> 可手动导入 B站登录态\n"
            "• 直接发送 <code>x_cookies.txt</code> 可更新 X 登录 Cookie（用于年龄限制/敏感推文）"
        )
        await message.answer(text, parse_mode="HTML", disable_web_page_preview=True)

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        mid = get_cookie_mid(settings.bili_cookies_path)
        if settings.bili_cookies_path.exists():
            ok, detail = await renew_cookies(
                settings.bili_cookies_path, proxy=settings.proxy_url
            )
            bili_state = f"✅ 有效（UID: {mid}）" if ok else f"⚠️ 异常（{html.escape(detail[:120])}）"
        else:
            bili_state = "❌ 未登录（请发送 /login 扫码）"

        x_cookie_state = (
            "✅ 已配置" if settings.x_cookies_path.exists() else "未配置（默认免登录公开抓取）"
        )
        gemini_state = "✅ 已配置" if settings.gemini_api_key else "⚠️ 未配置（将使用兜底标题）"
        stats = await db.get_stats()
        cur = (
            f"处理中：{queue.current_job.ref.tweet_id}"
            if queue.current_job
            else "空闲"
        )

        text = (
            "<b>系统状态</b>\n\n"
            f"<b>B站登录态：</b>{bili_state}\n"
            f"<b>X Cookies：</b>{x_cookie_state}\n"
            f"<b>Gemini API：</b>{gemini_state}\n"
            f"<b>队列状态：</b>{cur}（等待中 {queue.queue_size}）\n"
            f"<b>默认分区：</b>{settings.default_tid}\n"
            f"<b>累计记录：</b>共 {stats.get('total', 0)} 条"
            f"（成功 {stats.get('success', 0)} / 失败 {stats.get('failed', 0)}）"
        )
        await message.answer(text, parse_mode="HTML")

    @router.message(Command("history"))
    async def cmd_history(message: Message) -> None:
        rows = await db.get_recent_history(limit=10)
        if not rows:
            await message.answer("暂无投稿记录。")
            return
        lines = ["<b>最近投稿记录：</b>\n"]
        for r in rows:
            status = r["status"]
            icon = {"success": "✅", "failed": "❌"}.get(status, "⏳")
            title = html.escape((r["title"] or r["tweet_id"])[:35])
            if r["bvid"]:
                link = f'<a href="https://www.bilibili.com/video/{r["bvid"]}">{r["bvid"]}</a>'
            else:
                link = status
            lines.append(f"{icon} {title} — {link}")
        await message.answer("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)

    async def enqueue_tweet(
        target_message: Message,
        ref: TweetRef,
        label: str = "📥 已加入任务队列",
        force: bool = False,
    ) -> None:
        job_id = await db.create_job(ref.tweet_id, ref.canonical_url, status="queued")
        pos = queue.queue_size + (1 if queue.current_job else 0) + 1
        pos_note = f"（排队第 {pos} 位）" if pos > 1 else ""
        status_msg = await target_message.answer(
            f"{label}{pos_note}...\n{html.escape(ref.canonical_url)}",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await queue.enqueue(
            UploadJob(
                job_id=job_id,
                ref=ref,
                chat_id=status_msg.chat.id,
                status_message_id=status_msg.message_id,
                force=force,
            )
        )

    @router.message(Command("failed"))
    async def cmd_failed(message: Message) -> None:
        rows = await db.get_unresolved_failed(limit=20)
        if not rows:
            await message.answer("✅ 当前没有未解决的失败记录。")
            return
        lines = [f"<b>未解决的失败记录（共 {len(rows)} 条）：</b>\n"]
        for r in rows:
            title = html.escape((r.get("title") or r["tweet_id"])[:35])
            err = strip_ansi(r.get("error_message") or "").replace("\n", " ").strip()
            err_short = html.escape(err[-90:] if len(err) > 90 else err)
            lines.append(
                f"❌ <b>{title}</b>\n"
                f"   <code>{html.escape(r['tweet_url'])}</code>\n"
                f"   原因：{err_short or '未知错误'}"
            )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"🔁 一键重试全部 ({len(rows)} 条)",
                        callback_data="retry_all_failed",
                    )
                ]
            ]
        )
        await message.answer(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )

    async def _retry_all_unresolved(target_message: Message) -> int:
        rows = await db.get_unresolved_failed(limit=20)
        if not rows:
            await target_message.answer("✅ 当前没有需要重试的失败记录。")
            return 0
        count = 0
        for r in rows:
            if queue.is_tweet_active(r["tweet_id"]):
                continue
            refs = extract_tweet_refs(r["tweet_url"])
            if not refs:
                continue
            await enqueue_tweet(target_message, refs[0], label="🔄 已加入重试队列")
            count += 1
        if count == 0:
            await target_message.answer("ℹ️ 失败记录均已在队列中处理，请稍候。")
        else:
            await target_message.answer(
                f"🔁 已将 {count} 条失败任务重新入队，将按间隔 {settings.bili_min_interval_seconds} 秒串行投稿。"
            )
        return count

    @router.message(Command("retry"))
    async def cmd_retry(message: Message) -> None:
        await _retry_all_unresolved(message)

    @router.message(Command("version"))
    async def cmd_version(message: Message) -> None:
        wait_msg = await message.answer("正在检查各模块版本与上游更新...")
        local, upstream = await asyncio.gather(
            get_local_versions(),
            check_upstream_versions(settings.proxy_url),
        )
        await wait_msg.edit_text(format_version_report(local, upstream), parse_mode="HTML")

    @router.message(Command("update"))
    async def cmd_update(message: Message) -> None:
        parts = (message.text or "").strip().split()
        mode = "full" if len(parts) > 1 and parts[1].lower() == "full" else "fast"
        try:
            request_host_update(
                settings.data_dir,
                mode=mode,
                chat_id=message.chat.id,
            )
        except UpdateAlreadyRunningError as exc:
            await message.answer(f"⏳ {html.escape(str(exc))}", parse_mode="HTML")
            return
        except Exception as exc:
            await message.answer(f"❌ 发起更新失败：{html.escape(str(exc))}", parse_mode="HTML")
            return

        mode_label = "完整重建（含基础镜像与 ffmpeg）" if mode == "full" else "快速升级（biliup 与 Python 依赖）"
        busy_note = (
            "\n⚠️ 注意：当前有投稿任务正在处理，新镜像校验通过后重启容器可能会中断当前任务。"
            if queue.current_job or queue.queue_size > 0
            else ""
        )
        await message.answer(
            f"🔄 已向宿主机发送更新请求（模式：<b>{mode_label}</b>）。\n"
            "系统将先构建候选镜像并运行全量测试，通过后自动切换重启；完成后会推送版本对比报告。"
            f"{busy_note}",
            parse_mode="HTML",
        )

    @router.message(Command("login"))
    async def cmd_login(message: Message, bot: Bot) -> None:
        if login_lock.locked():
            await message.answer("已有正在进行的扫码登录任务，请完成或等待超时后再试。")
            return

        async with login_lock:
            wait_msg = await message.answer("正在向 B站请求登录二维码...")
            try:
                session = await create_tv_qrcode(proxy=settings.proxy_url)
            except Exception as exc:
                await wait_msg.edit_text(
                    f"❌ 获取二维码失败：{html.escape(str(exc))}", parse_mode="HTML"
                )
                return

            photo = BufferedInputFile(session.png_bytes, filename="bilibili_login_qr.png")
            qr_msg = await message.answer_photo(
                photo=photo,
                caption="请使用 <b>B站 App</b> 扫码登录（3分钟内有效）...",
                parse_mode="HTML",
            )
            try:
                await wait_msg.delete()
            except Exception:
                pass

            async def _on_status(state: str) -> None:
                if state == "scanned":
                    try:
                        await bot.edit_message_caption(
                            chat_id=qr_msg.chat.id,
                            message_id=qr_msg.message_id,
                            caption="📱 已扫码，请在手机 <b>B站 App</b> 上点击确认登录...",
                            parse_mode="HTML",
                        )
                    except TelegramBadRequest:
                        pass

            try:
                data = await poll_tv_qrcode(
                    session.auth_code,
                    settings.bili_cookies_path,
                    on_status=_on_status,
                    timeout=180,
                    proxy=settings.proxy_url,
                )
                mid = data.get("token_info", {}).get("mid")
                await bot.edit_message_caption(
                    chat_id=qr_msg.chat.id,
                    message_id=qr_msg.message_id,
                    caption=f"✅ <b>B站登录成功！</b>（UID: <code>{mid}</code>）\n已保存至 cookies.json。",
                    parse_mode="HTML",
                )
            except BiliLoginError as exc:
                try:
                    await bot.edit_message_caption(
                        chat_id=qr_msg.chat.id,
                        message_id=qr_msg.message_id,
                        caption=f"❌ {html.escape(str(exc))}",
                        parse_mode="HTML",
                    )
                except TelegramBadRequest:
                    pass
            except Exception as exc:
                logger.exception("Unexpected QR login error: %s", exc)
                try:
                    await bot.edit_message_caption(
                        chat_id=qr_msg.chat.id,
                        message_id=qr_msg.message_id,
                        caption=f"❌ 登录异常：{html.escape(str(exc))}",
                        parse_mode="HTML",
                    )
                except TelegramBadRequest:
                    pass

    @router.message(F.document)
    async def handle_document(message: Message, bot: Bot) -> None:
        doc = message.document
        if not doc:
            return
        fname = (doc.file_name or "").lower()
        caption = (message.caption or "").lower()

        is_bili_cookies = fname.endswith(".json") and "cookie" in fname or fname == "cookies.json"
        is_x_cookies = (
            fname == "x_cookies.txt"
            or (fname.endswith(".txt") and ("cookie" in fname or "xcookies" in caption))
        )

        if not (is_bili_cookies or is_x_cookies):
            # Fall through if caption happens to contain tweet links
            if message.caption and extract_tweet_refs(message.caption):
                await handle_text(message)
            return

        buf = io.BytesIO()
        await bot.download(doc, destination=buf)
        raw = buf.getvalue()

        if is_bili_cookies:
            ok, msg = validate_cookies_payload(raw)
            if not ok:
                await message.answer(
                    f"❌ cookies.json 校验失败：{html.escape(msg)}", parse_mode="HTML"
                )
                return
            settings.bili_cookies_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = settings.bili_cookies_path.with_suffix(".json.tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, settings.bili_cookies_path)

            renew_ok, renew_msg = await renew_cookies(
                settings.bili_cookies_path, proxy=settings.proxy_url
            )
            if renew_ok:
                await message.answer(f"✅ B站 <code>cookies.json</code> 已导入并验证有效！\n{html.escape(msg)}", parse_mode="HTML")
            else:
                await message.answer(
                    f"⚠️ <code>cookies.json</code> 已保存，但自动校验返回异常：\n<code>{html.escape(renew_msg[:300])}</code>",
                    parse_mode="HTML",
                )
        else:
            settings.x_cookies_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = settings.x_cookies_path.with_suffix(".txt.tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, settings.x_cookies_path)
            await message.answer(
                f"✅ X Cookie 文件已更新（<code>{len(raw)}</code> 字节），将在需要时自动用于抓取受限推文。",
                parse_mode="HTML",
            )

    @router.callback_query(F.data == "retry_all_failed")
    async def handle_retry_all_failed(callback: CallbackQuery) -> None:
        await callback.answer("正在重试全部失败任务...")
        await _retry_all_unresolved(callback.message)

    @router.callback_query(F.data.startswith("retry:"))
    async def handle_retry_single(callback: CallbackQuery) -> None:
        tweet_id = (callback.data or "").split(":", 1)[1].strip()
        if not tweet_id:
            await callback.answer("无效的推文 ID", show_alert=True)
            return
        if queue.is_tweet_active(tweet_id):
            await callback.answer("该任务已在队列中处理", show_alert=True)
            return
        record = await db.find_latest_by_tweet_id(tweet_id)
        if not record:
            await callback.answer("未找到历史推文记录，请直接重发链接", show_alert=True)
            return
        refs = extract_tweet_refs(record["tweet_url"])
        if not refs:
            await callback.answer("历史链接异常，请直接重发链接", show_alert=True)
            return
        await callback.answer("已加入重试队列")
        await enqueue_tweet(callback.message, refs[0], label="🔄 已加入重试队列")

    @router.callback_query(F.data.startswith("force:"))
    async def handle_force_reupload(callback: CallbackQuery) -> None:
        tweet_id = (callback.data or "").split(":", 1)[1].strip()
        if not tweet_id:
            await callback.answer("无效的推文 ID", show_alert=True)
            return

        record = await db.find_latest_by_tweet_id(tweet_id)
        if not record:
            await callback.answer("未找到历史推文记录，请直接重发链接", show_alert=True)
            return

        refs = extract_tweet_refs(record["tweet_url"])
        if not refs:
            await callback.answer("历史链接异常，请直接重发链接", show_alert=True)
            return

        await callback.answer("已加入强制重传队列")
        await enqueue_tweet(callback.message, refs[0], label="🔁 已加入强制重传队列", force=True)

    @router.message(F.text | F.caption)
    async def handle_text(message: Message) -> None:
        content = message.text or message.caption or ""
        refs = extract_tweet_refs(content)
        if not refs:
            return

        for ref in refs:
            existing = await db.find_latest_success(ref.tweet_id)
            if existing and existing.get("bvid"):
                bvid = existing["bvid"]
                title = html.escape(existing.get("title") or ref.tweet_id)
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="🔁 强制重传",
                                callback_data=f"force:{ref.tweet_id}",
                            )
                        ]
                    ]
                )
                await message.answer(
                    f"ℹ️ 该推文已经发布过了：\n"
                    f"<b>标题：</b>{title}\n"
                    f'🔗 <a href="https://www.bilibili.com/video/{bvid}">{bvid}</a>',
                    parse_mode="HTML",
                    reply_markup=kb,
                    disable_web_page_preview=True,
                )
                continue

            await enqueue_tweet(message, ref)

    return router
