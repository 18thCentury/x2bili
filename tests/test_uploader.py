import asyncio
from pathlib import Path

import pytest

from app.config import Settings
from app.translator import BiliMetadata
from app.uploader import (
    BiliRateLimitError,
    build_biliup_command,
    is_rate_limit_error,
    strip_ansi,
    upload_videos,
)


def test_build_biliup_command_includes_yes_submit_and_metadata(tmp_path: Path):
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"img")
    v1 = tmp_path / "p1.mp4"
    v2 = tmp_path / "p2.mp4"

    settings = Settings(data_dir=tmp_path, bili_line="bda2", bili_limit=2, bili_submit="web")
    meta = BiliMetadata(
        title="测试标题",
        desc="测试简介",
        tid=138,
        tags=["tag1", "tag2"],
        source_url="https://x.com/u/status/123",
    )

    cmd = build_biliup_command([v1, v2], meta, cover, settings)
    assert cmd[:4] == ["biliup", "--yes", "-u", str(settings.bili_cookies_path)]
    assert "upload" in cmd
    assert "--submit" in cmd and "web" in cmd
    assert "--line" in cmd and "bda2" in cmd
    assert "--limit" in cmd and "2" in cmd
    assert "--copyright" in cmd and "2" in cmd
    assert "--source" in cmd and "https://x.com/u/status/123" in cmd
    assert "--tid" in cmd and "138" in cmd
    assert "--title" in cmd and "测试标题" in cmd
    assert "--desc" in cmd and "测试简介" in cmd
    assert "--tag" in cmd and "tag1,tag2" in cmd
    assert "--cover" in cmd and str(cover) in cmd
    assert cmd[-2:] == [str(v1), str(v2)]


def test_strip_ansi_and_rate_limit_detection():
    noisy = "\x1b[2m2026-12-29 15:13:14\x1b[0m \x1b[32mINFO\x1b[0m code: 21566 投稿过于频繁"
    cleaned = strip_ansi(noisy)
    assert "\x1b" not in cleaned
    assert "21566" in cleaned
    assert is_rate_limit_error(noisy) is True
    assert is_rate_limit_error("some other error") is False


@pytest.mark.asyncio
async def test_upload_videos_falls_back_on_21566(tmp_path: Path, monkeypatch):
    cookies = tmp_path / "cookies.json"
    cookies.write_text("{}", encoding="utf-8")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")

    settings = Settings(data_dir=tmp_path, bili_submit="web")
    meta = BiliMetadata(
        title="标题",
        desc="简介",
        tid=21,
        tags=["t1"],
        source_url="https://x.com/a/status/1",
    )

    seen_submits: list[str] = []
    statuses: list[str] = []

    class FakeProc:
        def __init__(self, rc: int, out: bytes) -> None:
            self.returncode = rc
            self._out = out

        async def communicate(self):
            return self._out, b""

    async def fake_exec(*cmd, **kwargs):
        idx = cmd.index("--submit")
        mode = cmd[idx + 1]
        seen_submits.append(mode)
        if mode == "web":
            return FakeProc(1, b"ResponseData { code: 21566, message: \"\xe6\x8a\x95\xe7\xa8\xbf\xe8\xbf\x87\xe4\xba\x8e\xe9\xa2\x91\xe7\xb9\x81\" }")
        return FakeProc(0, b"Upload success BV1ab411c7mD")

    async def fake_sleep(_):
        return None

    async def on_status(msg: str):
        statuses.append(msg)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    res = await upload_videos([video], meta, None, settings, on_status=on_status)
    assert res.bvid == "BV1ab411c7mD"
    assert seen_submits == ["web", "b-cut-android"]
    assert statuses and "21566" in statuses[0]


@pytest.mark.asyncio
async def test_upload_videos_raises_rate_limit_when_all_modes_fail(tmp_path: Path, monkeypatch):
    cookies = tmp_path / "cookies.json"
    cookies.write_text("{}", encoding="utf-8")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")

    settings = Settings(data_dir=tmp_path, bili_submit="web")
    meta = BiliMetadata(title="t", desc="d", tid=21, tags=["x"], source_url="https://x.com/a/status/1")

    class FakeProc:
        returncode = 1

        async def communicate(self):
            return b"code: 21566", b""

    async def fake_exec(*cmd, **kwargs):
        return FakeProc()

    async def fake_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    with pytest.raises(BiliRateLimitError):
        await upload_videos([video], meta, None, settings)
