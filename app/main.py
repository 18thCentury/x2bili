from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import BotCommand

from app.bot import create_router
from app.config import Settings
from app.db import Database
from app.worker import UploadTaskQueue


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


async def _run() -> None:
    _setup_logging()
    logger = logging.getLogger("x2bili")
    settings = Settings.from_env()

    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN 未设置，请先配置 .env 文件。")
    if not settings.allowed_user_ids:
        logger.warning("ALLOWED_USER_IDS 未设置，Bot 将拒绝所有用户的消息！")

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)

    db = Database(settings.db_path)
    await db.init()

    session = AiohttpSession(proxy=settings.proxy_url) if settings.proxy_url else None
    bot = Bot(token=settings.telegram_bot_token, session=session)
    queue = UploadTaskQueue(bot=bot, db=db, settings=settings)

    dp = Dispatcher()
    dp.include_router(create_router(settings=settings, db=db, queue=queue))

    try:
        await bot.set_my_commands(
            [
                BotCommand(command="login", description="扫码登录 B站账号"),
                BotCommand(command="status", description="查看登录态与队列状态"),
                BotCommand(command="history", description="查看最近投稿记录"),
                BotCommand(command="failed", description="查看未解决的失败记录"),
                BotCommand(command="retry", description="一键重试所有失败记录"),
                BotCommand(command="version", description="查看各功能模块版本与更新"),
                BotCommand(command="update", description="更新各功能模块与镜像"),
                BotCommand(command="help", description="使用说明"),
            ]
        )
    except Exception as exc:
        logger.warning("Failed to set bot commands: %s", exc)

    queue.start()
    logger.info("x2bili bot started (allowed_users=%s, proxy=%s)", settings.allowed_user_ids, settings.proxy_url)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await queue.stop()
        await db.close()
        await bot.session.close()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
