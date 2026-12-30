import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import worker as worker_mod
from app.config import Settings
from app.db import Database
from app.translator import BiliMetadata
from app.twitter import TweetData, TweetRef
from app.uploader import BiliAuthExpiredError, BiliRateLimitError, UploadResult
from app.worker import UploadJob, UploadTaskQueue


class DummyBot:
    def __init__(self):
        self.edits = []
        self.sent = []

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs)

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))


def _sample_tweet() -> TweetData:
    return TweetData(
        tweet_id="12345",
        handle="demo",
        author_name="Demo",
        text="hello",
        canonical_url="https://x.com/demo/status/12345",
        media_source_url="https://x.com/demo/status/12345",
        used_quote_media=True,
    )


def _sample_meta() -> BiliMetadata:
    return BiliMetadata(
        title="中文标题",
        desc="简介",
        tid=21,
        tags=["日常"],
        source_url="https://x.com/demo/status/12345",
    )


@pytest.mark.asyncio
async def test_worker_process_job_success_and_cleanup(tmp_path: Path, monkeypatch):
    settings = Settings(
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        bili_min_interval_seconds=0,
    )
    db = Database(settings.db_path)
    await db.init()
    bot = DummyBot()
    q = UploadTaskQueue(bot=bot, db=db, settings=settings)

    async def fake_download(tweet, work_dir: Path, **kwargs):
        work_dir.mkdir(parents=True, exist_ok=True)
        vid = work_dir / "raw_01.mp4"
        vid.write_bytes(b"mp4")
        return [vid], None

    monkeypatch.setattr(worker_mod, "fetch_tweet_metadata", AsyncMock(return_value=_sample_tweet()))
    monkeypatch.setattr(worker_mod, "download_tweet_media", fake_download)
    monkeypatch.setattr(worker_mod, "normalize_video_for_bilibili", AsyncMock(side_effect=lambda inp, out: inp))
    monkeypatch.setattr(worker_mod, "generate_bili_metadata", AsyncMock(return_value=_sample_meta()))
    monkeypatch.setattr(
        worker_mod,
        "upload_videos",
        AsyncMock(return_value=UploadResult(bvid="BV1xx411c7mD", raw_output="ok")),
    )

    try:
        ref = TweetRef(handle="demo", tweet_id="12345")
        job_id = await db.create_job(ref.tweet_id, ref.canonical_url)
        await q._process_job(UploadJob(job_id=job_id, ref=ref, chat_id=100, status_message_id=1))

        row = await db.find_latest_success("12345")
        assert row is not None and row["bvid"] == "BV1xx411c7mD"
        assert "发布成功" in bot.edits[-1]["text"]
        assert "BV1xx411c7mD" in bot.edits[-1]["text"]
        # Temp directory cleaned up
        assert list(settings.tmp_dir.glob("12345_*")) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_worker_retries_on_rate_limit_and_enforces_cooldown(tmp_path: Path, monkeypatch):
    settings = Settings(
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        bili_min_interval_seconds=10,
        bili_max_retries=2,
    )
    db = Database(settings.db_path)
    await db.init()
    bot = DummyBot()
    q = UploadTaskQueue(bot=bot, db=db, settings=settings)
    q._last_upload_ts = time.monotonic()  # trigger cooldown wait

    sleeps = []

    async def fake_sleep(secs):
        sleeps.append(secs)

    async def fake_download(tweet, work_dir: Path, **kwargs):
        work_dir.mkdir(parents=True, exist_ok=True)
        vid = work_dir / "raw_01.mp4"
        vid.write_bytes(b"mp4")
        return [vid], None

    upload_mock = AsyncMock(
        side_effect=[
            BiliRateLimitError("21566"),
            UploadResult(bvid="BV1yy411c7mD", raw_output="ok"),
        ]
    )

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(worker_mod, "fetch_tweet_metadata", AsyncMock(return_value=_sample_tweet()))
    monkeypatch.setattr(worker_mod, "download_tweet_media", fake_download)
    monkeypatch.setattr(worker_mod, "normalize_video_for_bilibili", AsyncMock(side_effect=lambda inp, out: inp))
    monkeypatch.setattr(worker_mod, "generate_bili_metadata", AsyncMock(return_value=_sample_meta()))
    monkeypatch.setattr(worker_mod, "upload_videos", upload_mock)

    try:
        ref = TweetRef(handle="demo", tweet_id="12345")
        job_id = await db.create_job(ref.tweet_id, ref.canonical_url)
        await q._process_job(UploadJob(job_id=job_id, ref=ref, chat_id=100, status_message_id=1))

        assert upload_mock.call_count == 2
        assert len(sleeps) == 2  # cooldown sleep + 60s backoff sleep
        assert sleeps[1] == 60
        row = await db.find_latest_success("12345")
        assert row is not None and row["bvid"] == "BV1yy411c7mD"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_worker_handles_auth_and_generic_errors_with_ansi_strip(tmp_path: Path, monkeypatch):
    settings = Settings(
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        bili_min_interval_seconds=0,
    )
    db = Database(settings.db_path)
    await db.init()
    bot = DummyBot()
    q = UploadTaskQueue(bot=bot, db=db, settings=settings)

    async def fake_download(tweet, work_dir: Path, **kwargs):
        work_dir.mkdir(parents=True, exist_ok=True)
        vid = work_dir / "raw_01.mp4"
        vid.write_bytes(b"mp4")
        return [vid], None

    monkeypatch.setattr(worker_mod, "fetch_tweet_metadata", AsyncMock(return_value=_sample_tweet()))
    monkeypatch.setattr(worker_mod, "download_tweet_media", fake_download)
    monkeypatch.setattr(worker_mod, "normalize_video_for_bilibili", AsyncMock(side_effect=lambda inp, out: inp))
    monkeypatch.setattr(worker_mod, "generate_bili_metadata", AsyncMock(return_value=_sample_meta()))
    monkeypatch.setattr(
        worker_mod,
        "upload_videos",
        AsyncMock(side_effect=BiliAuthExpiredError("\x1b[31mexpired\x1b[0m")),
    )

    try:
        ref = TweetRef(handle="demo", tweet_id="12345")
        j1 = await db.create_job(ref.tweet_id, ref.canonical_url)
        await q._process_job(UploadJob(job_id=j1, ref=ref, chat_id=100, status_message_id=1))
        assert "登录态失效" in bot.edits[-1]["text"]
        assert "\x1b" not in bot.edits[-1]["text"]
        assert bot.edits[-1]["reply_markup"] is not None

        monkeypatch.setattr(
            worker_mod,
            "upload_videos",
            AsyncMock(side_effect=RuntimeError("\x1b[33mboom\x1b[0m")),
        )
        j2 = await db.create_job(ref.tweet_id, ref.canonical_url)
        await q._process_job(UploadJob(job_id=j2, ref=ref, chat_id=100, status_message_id=2))
        row = await db.find_latest_by_tweet_id("12345")
        assert row["status"] == "failed"
        assert "\x1b" not in row["error_message"]
        assert "处理失败" in bot.edits[-1]["text"]
        assert bot.edits[-1]["reply_markup"] is not None
        assert list(settings.tmp_dir.glob("12345_*")) == []
    finally:
        await db.close()
