import json
import os
import time
from pathlib import Path

import pytest

from app import updater
from app.updater import (
    IN_PROGRESS_FILENAME,
    STALE_LOCK_SECONDS,
    TRIGGER_FILENAME,
    UpdateAlreadyRunningError,
    check_upstream_versions,
    format_version_report,
    get_local_versions,
    request_host_update,
)


def test_format_version_report_detects_updates_and_missing():
    local = {
        "biliup": "1.5.1",
        "yt-dlp": "2026.12.12",
        "aiogram": "3.34.0",
        "google-genai": "3.12.0",
        "ffmpeg": "7.1.6",
        "httpx": "0.29.0",
        "python": "3.12.16",
        "build_time": "2026-12-29T05:00:00Z",
    }
    upstream = {
        "biliup": "v1.5.2",
        "yt-dlp": "2026.12.12",
        "aiogram": "3.34.0",
        "google-genai": None,
    }
    report = format_version_report(local, upstream)
    assert "1.5.1" in report and "1.5.2" in report and "⬆️" in report
    assert "2026.12.12" in report and "✅" in report
    assert "检查失败" in report
    assert "/update" in report


def test_format_version_report_all_up_to_date():
    local = {
        "biliup": "1.5.1",
        "yt-dlp": "2026.12.12",
        "aiogram": "3.34.0",
        "google-genai": "3.12.0",
        "ffmpeg": "7.1.6",
        "httpx": "0.29.0",
        "python": "3.12.16",
        "build_time": "2026-12-29T05:00:00Z",
    }
    upstream = {
        "biliup": "v1.5.1",
        "yt-dlp": "2026.12.12",
        "aiogram": "3.34.0",
        "google-genai": "3.12.0",
    }
    report = format_version_report(local, upstream)
    assert "均已是最新版本" in report
    assert "⬆️" not in report


def test_request_host_update_creates_trigger_and_respects_lock(tmp_path: Path):
    target = request_host_update(tmp_path, mode="full", chat_id=123456)
    assert target == tmp_path / TRIGGER_FILENAME
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["mode"] == "full"
    assert data["chat_id"] == 123456
    assert data["requested_at"]

    # Fresh lock blocks new request
    lock = tmp_path / IN_PROGRESS_FILENAME
    lock.write_text("running", encoding="utf-8")
    with pytest.raises(UpdateAlreadyRunningError):
        request_host_update(tmp_path, mode="fast", chat_id=123456)

    # Stale lock (> 30 min) is ignored
    old_ts = time.time() - STALE_LOCK_SECONDS - 60
    os.utime(lock, (old_ts, old_ts))
    target2 = request_host_update(tmp_path, mode="fast", chat_id=123456)
    data2 = json.loads(target2.read_text(encoding="utf-8"))
    assert data2["mode"] == "fast"


@pytest.mark.asyncio
async def test_get_local_and_check_upstream_versions(monkeypatch):
    local = await get_local_versions()
    assert "python" in local
    assert "ffmpeg" in local

    class FakeResp:
        def __init__(self, url: str):
            self.status_code = 200
            self._url = url

        def json(self):
            if "github.com" in self._url:
                return {"tag_name": "v1.5.2"}
            return {"info": {"version": "9.9.9"}}

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def get(self, url, **kwargs):
            return FakeResp(url)

    monkeypatch.setattr(updater.httpx, "AsyncClient", FakeClient)
    upstream = await check_upstream_versions(None)
    assert upstream["biliup"] == "v1.5.2"
    assert upstream["yt-dlp"] == "9.9.9"
