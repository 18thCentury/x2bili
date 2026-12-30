from pathlib import Path

import pytest

from app.db import Database


@pytest.mark.asyncio
async def test_db_lifecycle_and_dedup(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    await db.init()
    try:
        j1 = await db.create_job("111", "https://x.com/a/status/111")
        assert await db.find_latest_success("111") is None

        await db.update_job(j1, status="success", bvid="BV1xx411c7mD", title="测试标题")
        found = await db.find_latest_success("111")
        assert found is not None
        assert found["bvid"] == "BV1xx411c7mD"

        j2 = await db.create_job("222", "https://x.com/b/status/222")
        await db.update_job(j2, status="failed", error_message="boom")

        history = await db.get_recent_history(limit=5)
        assert [r["id"] for r in history] == [j2, j1]

        stats = await db.get_stats()
        assert stats["total"] == 2
        assert stats["success"] == 1
        assert stats["failed"] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_db_get_unresolved_failed_excludes_later_success(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    await db.init()
    try:
        # 111 failed then succeeded -> excluded
        a1 = await db.create_job("111", "https://x.com/a/status/111")
        await db.update_job(a1, status="failed", error_message="err1")
        a2 = await db.create_job("111", "https://x.com/a/status/111")
        await db.update_job(a2, status="success", bvid="BV1aa411c7mD")

        # 222 failed twice -> included once (latest row)
        b1 = await db.create_job("222", "https://x.com/b/status/222")
        await db.update_job(b1, status="failed", error_message="first")
        b2 = await db.create_job("222", "https://x.com/b/status/222")
        await db.update_job(b2, status="failed", error_message="second")

        # 333 failed once -> included
        c1 = await db.create_job("333", "https://x.com/c/status/333")
        await db.update_job(c1, status="failed", error_message="rate limited")

        unresolved = await db.get_unresolved_failed(limit=10)
        assert [r["id"] for r in unresolved] == [b2, c1]
        assert unresolved[0]["error_message"] == "second"
    finally:
        await db.close()
