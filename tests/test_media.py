import asyncio
from pathlib import Path

import pytest

from app.media import normalize_video_for_bilibili, probe_video


@pytest.mark.asyncio
async def test_normalize_adds_silent_audio_for_muted_h264(tmp_path: Path):
    src = tmp_path / "muted.mp4"
    out = tmp_path / "ready.mp4"

    # Generate a 1-second video-only H.264 yuv420p MP4
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=160x120:d=1",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(src),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()
    assert proc.returncode == 0

    src_probe = await probe_video(src)
    assert src_probe.video_codec == "h264"
    assert src_probe.audio_codec is None

    result = await normalize_video_for_bilibili(src, out)
    assert result == out
    out_probe = await probe_video(out)
    assert out_probe.video_codec == "h264"
    assert out_probe.audio_codec == "aac"

    # Re-running on already compatible MP4 should skip re-encoding
    skipped = await normalize_video_for_bilibili(out, tmp_path / "ready2.mp4")
    assert skipped == out


@pytest.mark.asyncio
async def test_normalize_transcodes_non_h264_video(tmp_path: Path):
    src = tmp_path / "mpeg4.avi"
    out = tmp_path / "transcoded.mp4"

    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=160x120:d=1",
        "-c:v",
        "mpeg4",
        str(src),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()
    assert proc.returncode == 0

    result = await normalize_video_for_bilibili(src, out)
    assert result == out
    probe = await probe_video(out)
    assert probe.video_codec == "h264"
    assert probe.pix_fmt == "yuv420p"
    assert probe.audio_codec == "aac"
