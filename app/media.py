from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VideoProbe:
    video_codec: Optional[str]
    pix_fmt: Optional[str]
    audio_codec: Optional[str]
    format_name: str
    duration: float


async def probe_video(path: Path) -> VideoProbe:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {stderr.decode('utf-8', 'replace').strip()}")

    data = json.loads(stdout.decode("utf-8", "replace"))
    v_codec: Optional[str] = None
    pix_fmt: Optional[str] = None
    a_codec: Optional[str] = None

    for stream in data.get("streams") or []:
        ctype = stream.get("codec_type")
        if ctype == "video" and v_codec is None:
            v_codec = str(stream.get("codec_name") or "").lower()
            pix_fmt = str(stream.get("pix_fmt") or "").lower()
        elif ctype == "audio" and a_codec is None:
            a_codec = str(stream.get("codec_name") or "").lower()

    fmt = data.get("format") or {}
    format_name = str(fmt.get("format_name") or "").lower()
    try:
        duration = float(fmt.get("duration") or 0.0)
    except ValueError:
        duration = 0.0

    return VideoProbe(
        video_codec=v_codec,
        pix_fmt=pix_fmt,
        audio_codec=a_codec,
        format_name=format_name,
        duration=duration,
    )


async def normalize_video_for_bilibili(input_path: Path, output_path: Path) -> Path:
    """Ensure video is Bilibili-compatible MP4 (H.264 yuv420p + AAC/MP3 audio).

    - Already compatible MP4 -> returns input_path directly (zero re-encode).
    - Compatible H.264 video without audio (e.g. X GIF) -> stream-copies video and adds silent AAC track.
    - Incompatible codec/container/pix_fmt -> transcodes to H.264 yuv420p + AAC.
    """
    info = await probe_video(input_path)
    video_ok = info.video_codec == "h264" and info.pix_fmt == "yuv420p"
    audio_ok = info.audio_codec in {"aac", "mp3"}
    container_ok = input_path.suffix.lower() == ".mp4" and "mp4" in info.format_name

    if video_ok and audio_ok and container_ok:
        logger.info("Video already compatible, skipping transcode: %s", input_path.name)
        return input_path

    if video_ok and info.audio_codec is None:
        logger.info("Adding silent AAC audio track for muted video/GIF: %s", input_path.name)
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(input_path),
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    elif info.audio_codec is not None:
        logger.info(
            "Transcoding video to H.264/AAC (was %s/%s/%s): %s",
            info.video_codec,
            info.pix_fmt,
            info.audio_codec,
            input_path.name,
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(input_path),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    else:
        logger.info(
            "Transcoding muted video to H.264 + silent AAC (was %s/%s): %s",
            info.video_codec,
            info.pix_fmt,
            input_path.name,
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(input_path),
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(output_path),
        ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"ffmpeg 转码失败: {err[-400:]}")
    return output_path
