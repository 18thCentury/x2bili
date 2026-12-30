import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import bot as bot_mod
from app.config import Settings
from app.db import Database
from app.updater import UpdateAlreadyRunningError


class FakeMessage:
    def __init__(self, text: str = "", user_id: int = 100, chat_id: int = 100, document=None, caption=None):
        self.text = text
        self.caption = caption
        self.document = document
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = SimpleNamespace(id=chat_id)
        self.message_id = 1
        self.replies: list[tuple[str, dict]] = []

    async def answer(self, text: str, **kwargs):
        self.replies.append((text, kwargs))
        msg = FakeMessage(text=text, user_id=self.from_user.id, chat_id=self.chat.id)
        msg.message_id = len(self.replies) + 10
        self.last_wait_msg = msg
        return msg

    async def edit_text(self, text: str, **kwargs):
        self.text = text
        self.replies.append((text, kwargs))
        return self


class FakeCallback:
    def __init__(self, data: str, user_id: int = 100, chat_id: int = 100):
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = FakeMessage(user_id=user_id, chat_id=chat_id)
        self.answers: list[tuple[str, dict]] = []

    async def answer(self, text: str = "", **kwargs):
        self.answers.append((text, kwargs))


class FakeQueue:
    def __init__(self):
        self.enqueued = []
        self.queue_size = 0
        self.current_job = None
        self._active = set()

    def is_tweet_active(self, tweet_id: str) -> bool:
        return tweet_id in self._active

    async def enqueue(self, job):
        self.enqueued.append(job)
        self._active.add(job.ref.tweet_id)
        return len(self.enqueued)


def _get_handler(router, command_or_name: str):
    for h in router.message.handlers:
        if h.callback.__name__ == command_or_name:
            return h.callback
    for h in router.callback_query.handlers:
        if h.callback.__name__ == command_or_name:
            return h.callback
    raise AssertionError(f"Handler {command_or_name} not found")


@pytest.mark.asyncio
async def test_allowed_user_filter():
    f_allow = bot_mod.AllowedUserFilter({100, 200})
    assert await f_allow(FakeMessage(user_id=100)) is True
    assert await f_allow(FakeMessage(user_id=999)) is False

    f_empty = bot_mod.AllowedUserFilter(set())
    assert await f_empty(FakeMessage(user_id=100)) is False

    no_user = SimpleNamespace(from_user=None)
    assert await f_allow(no_user) is False


@pytest.mark.asyncio
async def test_bot_commands_status_history_version_update(tmp_path: Path, monkeypatch):
    settings = Settings(
        data_dir=tmp_path,
        tmp_dir=tmp_path / "tmp",
        allowed_user_ids_raw="100",
        gemini_api_key="test-key",
    )
    db = Database(settings.db_path)
    await db.init()
    queue = FakeQueue()
    router = bot_mod.create_router(settings, db, queue)

    try:
        # /start
        m_start = FakeMessage("/start")
        await _get_handler(router, "cmd_start")(m_start)
        assert "/failed" in m_start.replies[0][0]
        assert "/update" in m_start.replies[0][0]

        # /status without cookies
        m_status = FakeMessage("/status")
        await _get_handler(router, "cmd_status")(m_status)
        assert "未登录" in m_status.replies[0][0]

        # /status with cookies
        settings.bili_cookies_path.write_text(
            json.dumps({"token_info": {"mid": 42, "access_token": "tok"}, "cookie_info": {}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(bot_mod, "renew_cookies", AsyncMock(return_value=(True, "ok")))
        m_status2 = FakeMessage("/status")
        await _get_handler(router, "cmd_status")(m_status2)
        assert "UID: 42" in m_status2.replies[0][0]

        # /history empty
        m_hist_empty = FakeMessage("/history")
        await _get_handler(router, "cmd_history")(m_hist_empty)
        assert "暂无" in m_hist_empty.replies[0][0]

        # /history populated
        j1 = await db.create_job("111", "https://x.com/a/status/111")
        await db.update_job(j1, status="success", bvid="BV1xx411c7mD", title="成功视频")
        m_hist = FakeMessage("/history")
        await _get_handler(router, "cmd_history")(m_hist)
        assert "BV1xx411c7mD" in m_hist.replies[0][0]

        # /version
        monkeypatch.setattr(
            bot_mod,
            "get_local_versions",
            AsyncMock(return_value={"biliup": "1.5.1", "yt-dlp": "2026.12.12"}),
        )
        monkeypatch.setattr(
            bot_mod,
            "check_upstream_versions",
            AsyncMock(return_value={"biliup": "v1.5.1", "yt-dlp": "2026.12.12"}),
        )
        m_ver = FakeMessage("/version")
        await _get_handler(router, "cmd_version")(m_ver)
        assert "当前模块版本" in m_ver.replies[0][1].get("text", "") or m_ver.replies[0][0]

        # /update fast & full
        m_upd = FakeMessage("/update")
        await _get_handler(router, "cmd_update")(m_upd)
        assert "快速升级" in m_upd.replies[0][0]
        trigger = json.loads((settings.data_dir / ".update_requested").read_text(encoding="utf-8"))
        assert trigger["mode"] == "fast"

        m_upd_full = FakeMessage("/update full")
        await _get_handler(router, "cmd_update")(m_upd_full)
        assert "完整重建" in m_upd_full.replies[0][0]

        # /update when already running
        monkeypatch.setattr(
            bot_mod,
            "request_host_update",
            lambda *a, **k: (_ for _ in ()).throw(UpdateAlreadyRunningError("busy")),
        )
        m_upd_busy = FakeMessage("/update")
        await _get_handler(router, "cmd_update")(m_upd_busy)
        assert "busy" in m_upd_busy.replies[0][0]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_bot_text_dedup_failed_retry_and_callbacks(tmp_path: Path):
    settings = Settings(data_dir=tmp_path, tmp_dir=tmp_path / "tmp", allowed_user_ids_raw="100")
    db = Database(settings.db_path)
    await db.init()
    queue = FakeQueue()
    router = bot_mod.create_router(settings, db, queue)

    try:
        # /failed empty
        m_f0 = FakeMessage("/failed")
        await _get_handler(router, "cmd_failed")(m_f0)
        assert "没有未解决" in m_f0.replies[0][0]

        # New tweet link enqueues job
        m_new = FakeMessage("看这个 https://x.com/u/status/1001")
        await _get_handler(router, "handle_text")(m_new)
        assert len(queue.enqueued) == 1
        assert queue.enqueued[0].ref.tweet_id == "1001"

        # Duplicate successful tweet returns BV + force button
        j_ok = await db.create_job("2002", "https://x.com/u/status/2002")
        await db.update_job(j_ok, status="success", bvid="BV1ab411c7mD", title="已发视频")
        m_dup = FakeMessage("https://x.com/u/status/2002")
        await _get_handler(router, "handle_text")(m_dup)
        assert "BV1ab411c7mD" in m_dup.replies[0][0]
        assert m_dup.replies[0][1]["reply_markup"] is not None

        # Force reupload callback
        cb_force = FakeCallback("force:2002")
        await _get_handler(router, "handle_force_reupload")(cb_force)
        assert any(j.ref.tweet_id == "2002" and j.force for j in queue.enqueued)

        # Unresolved failed record -> /failed and /retry
        j_fail = await db.create_job("3003", "https://x.com/v/status/3003")
        await db.update_job(j_fail, status="failed", title="失败视频", error_message="\x1b[31mcode: 21566\x1b[0m")

        m_f = FakeMessage("/failed")
        await _get_handler(router, "cmd_failed")(m_f)
        assert "失败视频" in m_f.replies[0][0]
        assert "\x1b" not in m_f.replies[0][0]
        assert "21566" in m_f.replies[0][0]

        m_retry = FakeMessage("/retry")
        await _get_handler(router, "cmd_retry")(m_retry)
        assert any(j.ref.tweet_id == "3003" for j in queue.enqueued)

        # Single retry callback for an inactive failed record
        j_fail2 = await db.create_job("4004", "https://x.com/v/status/4004")
        await db.update_job(j_fail2, status="failed", title="单条重试", error_message="err")
        cb_retry = FakeCallback("retry:4004")
        await _get_handler(router, "handle_retry_single")(cb_retry)
        assert any(j.ref.tweet_id == "4004" for j in queue.enqueued)

        # Retry callback skips already active tweet
        cb_active = FakeCallback("retry:4004")
        await _get_handler(router, "handle_retry_single")(cb_active)
        assert cb_active.answers[0][1].get("show_alert") is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_bot_handle_document_cookies_import(tmp_path: Path, monkeypatch):
    settings = Settings(data_dir=tmp_path, tmp_dir=tmp_path / "tmp", allowed_user_ids_raw="100")
    db = Database(settings.db_path)
    await db.init()
    queue = FakeQueue()
    router = bot_mod.create_router(settings, db, queue)

    class FakeBot:
        def __init__(self, payload: bytes):
            self.payload = payload

        async def download(self, doc, destination):
            destination.write(self.payload)

    try:
        handler = _get_handler(router, "handle_document")

        # Invalid cookies.json
        msg_bad = FakeMessage(document=SimpleNamespace(file_name="cookies.json"))
        await handler(msg_bad, FakeBot(b'{"bad": true}'))
        assert "校验失败" in msg_bad.replies[0][0]

        # Valid cookies.json
        valid = json.dumps(
            {"token_info": {"mid": 99, "access_token": "abc"}, "cookie_info": {"cookies": []}}
        ).encode("utf-8")
        monkeypatch.setattr(bot_mod, "renew_cookies", AsyncMock(return_value=(True, "ok")))
        msg_ok = FakeMessage(document=SimpleNamespace(file_name="cookies.json"))
        await handler(msg_ok, FakeBot(valid))
        assert "已导入并验证有效" in msg_ok.replies[0][0]
        assert settings.bili_cookies_path.exists()

        # x_cookies.txt
        msg_x = FakeMessage(document=SimpleNamespace(file_name="x_cookies.txt"))
        await handler(msg_x, FakeBot(b"# Netscape HTTP Cookie File\n"))
        assert "X Cookie 文件已更新" in msg_x.replies[0][0]
        assert settings.x_cookies_path.exists()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_bot_login_command_success_and_error(tmp_path: Path, monkeypatch):
    settings = Settings(data_dir=tmp_path, tmp_dir=tmp_path / "tmp", allowed_user_ids_raw="100")
    db = Database(settings.db_path)
    await db.init()
    queue = FakeQueue()
    router = bot_mod.create_router(settings, db, queue)

    class FakeMsg(FakeMessage):
        async def answer_photo(self, photo, **kwargs):
            self.replies.append(("PHOTO", kwargs))
            return FakeMessage(user_id=100, chat_id=100)

        async def delete(self):
            return None

    class FakeBot:
        def __init__(self):
            self.captions = []

        async def edit_message_caption(self, **kwargs):
            self.captions.append(kwargs["caption"])

    try:
        qr_session = SimpleNamespace(auth_code="ac", url="https://qr", png_bytes=b"\x89PNG")
        monkeypatch.setattr(bot_mod, "create_tv_qrcode", AsyncMock(return_value=qr_session))

        async def fake_poll(auth_code, cookies_path, on_status=None, **kwargs):
            if on_status:
                await on_status("scanned")
            return {"token_info": {"mid": 12345}}

        monkeypatch.setattr(bot_mod, "poll_tv_qrcode", fake_poll)
        msg = FakeMsg("/login")
        fb = FakeBot()
        await _get_handler(router, "cmd_login")(msg, fb)
        assert any("已扫码" in c for c in fb.captions)
        assert any("登录成功" in c for c in fb.captions)

        # Error creating QR
        monkeypatch.setattr(bot_mod, "create_tv_qrcode", AsyncMock(side_effect=RuntimeError("net err")))
        msg_err = FakeMsg("/login")
        await _get_handler(router, "cmd_login")(msg_err, fb)
        wait_msg = msg_err.replies[0]
        assert isinstance(wait_msg, tuple)
        # Verify the error reply was sent via edit_text on the wait message
        assert msg_err.last_wait_msg is not None
        assert any("获取二维码失败" in r[0] for r in msg_err.last_wait_msg.replies)
    finally:
        await db.close()
