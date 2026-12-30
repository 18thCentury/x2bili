from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

TWEET_URL_RE = re.compile(
    r"https?://(?:(?:www|mobile)\.)?(?:x|twitter|vxtwitter|fxtwitter|fixupx)\.com/"
    r"([A-Za-z0-9_]{1,32})/status/(\d+)",
    re.IGNORECASE,
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class TwitterFetchError(RuntimeError):
    """Failed to fetch tweet metadata or media."""


class NoVideoFoundError(TwitterFetchError):
    """Tweet contains no downloadable video or GIF."""


@dataclass(frozen=True)
class TweetRef:
    handle: str
    tweet_id: str

    @property
    def canonical_url(self) -> str:
        return f"https://x.com/{self.handle}/status/{self.tweet_id}"


@dataclass
class TweetData:
    tweet_id: str
    handle: str
    author_name: str
    text: str
    canonical_url: str
    media_source_url: str
    video_urls: list[str] = field(default_factory=list)
    thumbnail_url: Optional[str] = None
    quoted_author_name: Optional[str] = None
    quoted_author_handle: Optional[str] = None
    quoted_text: Optional[str] = None
    quoted_url: Optional[str] = None
    used_quote_media: bool = False


def extract_tweet_refs(text: str) -> list[TweetRef]:
    """Extract unique X/Twitter tweet references in order of appearance."""
    seen: set[str] = set()
    refs: list[TweetRef] = []
    for match in TWEET_URL_RE.finditer(text or ""):
        handle, tweet_id = match.group(1), match.group(2)
        if tweet_id in seen:
            continue
        seen.add(tweet_id)
        refs.append(TweetRef(handle=handle, tweet_id=tweet_id))
    return refs


def _pick_best_video_url(media_item: dict[str, Any]) -> Optional[str]:
    """Choose the highest-bitrate/resolution MP4 URL from an FxTwitter media object."""
    variants = media_item.get("variants") or []
    mp4_variants = [
        v for v in variants if isinstance(v, dict) and v.get("url") and (
            "mp4" in str(v.get("content_type", "")).lower()
            or str(v.get("url", "")).lower().split("?")[0].endswith(".mp4")
        )
    ]
    if mp4_variants:
        mp4_variants.sort(key=lambda v: int(v.get("bitrate") or 0), reverse=True)
        return str(mp4_variants[0]["url"])
    url = media_item.get("url")
    return str(url) if url else None


def _extract_videos_from_fx_tweet(tweet_obj: dict[str, Any]) -> tuple[list[str], Optional[str]]:
    media = tweet_obj.get("media") or {}
    raw_videos = media.get("videos") or []
    if not raw_videos and isinstance(media.get("all"), list):
        raw_videos = [
            m for m in media["all"] if isinstance(m, dict) and m.get("type") in {"video", "gif"}
        ]
    video_urls: list[str] = []
    thumbnail_url: Optional[str] = None
    for item in raw_videos:
        if not isinstance(item, dict):
            continue
        url = _pick_best_video_url(item)
        if url:
            video_urls.append(url)
        if not thumbnail_url and item.get("thumbnail_url"):
            thumbnail_url = str(item["thumbnail_url"])
    return video_urls, thumbnail_url


def parse_fxtwitter_response(ref: TweetRef, payload: dict[str, Any]) -> TweetData:
    """Parse an FxTwitter API JSON response into TweetData (supporting multi-video, GIF, Quote)."""
    tweet = payload.get("tweet")
    if not isinstance(tweet, dict):
        raise TwitterFetchError(f"FxTwitter 返回异常: {payload.get('message') or 'missing tweet'}")

    author = tweet.get("author") or {}
    handle = str(author.get("screen_name") or ref.handle)
    author_name = str(author.get("name") or handle)
    canonical_url = f"https://x.com/{handle}/status/{tweet.get('id') or ref.tweet_id}"
    text = str(tweet.get("text") or "").strip()

    video_urls, thumbnail_url = _extract_videos_from_fx_tweet(tweet)
    media_source_url = canonical_url
    used_quote_media = False

    quoted_author_name: Optional[str] = None
    quoted_author_handle: Optional[str] = None
    quoted_text: Optional[str] = None
    quoted_url: Optional[str] = None

    quote = tweet.get("quote")
    if isinstance(quote, dict):
        q_author = quote.get("author") or {}
        quoted_author_handle = str(q_author.get("screen_name") or "") or None
        quoted_author_name = str(q_author.get("name") or quoted_author_handle or "") or None
        quoted_text = str(quote.get("text") or "").strip() or None
        q_url = quote.get("url")
        q_id = quote.get("id")
        if q_url:
            quoted_url = str(q_url)
        elif quoted_author_handle and q_id:
            quoted_url = f"https://x.com/{quoted_author_handle}/status/{q_id}"

        if not video_urls:
            q_videos, q_thumb = _extract_videos_from_fx_tweet(quote)
            if q_videos:
                video_urls = q_videos
                thumbnail_url = q_thumb
                used_quote_media = True
                if quoted_url:
                    media_source_url = quoted_url

    return TweetData(
        tweet_id=str(tweet.get("id") or ref.tweet_id),
        handle=handle,
        author_name=author_name,
        text=text,
        canonical_url=canonical_url,
        media_source_url=media_source_url,
        video_urls=video_urls,
        thumbnail_url=thumbnail_url,
        quoted_author_name=quoted_author_name,
        quoted_author_handle=quoted_author_handle,
        quoted_text=quoted_text,
        quoted_url=quoted_url,
        used_quote_media=used_quote_media,
    )


async def _run_ytdlp_json(
    url: str,
    proxy: Optional[str],
    cookies_path: Optional[Path] = None,
) -> dict[str, Any]:
    cmd = ["yt-dlp", "--dump-single-json", "--no-warnings", "--no-playlist"]
    if proxy:
        cmd.extend(["--proxy", proxy])
    if cookies_path and cookies_path.exists():
        cmd.extend(["--cookies", str(cookies_path)])
    cmd.append(url)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", "replace").strip()
        raise TwitterFetchError(f"yt-dlp 元数据抓取失败: {err[-400:]}")
    return json.loads(stdout.decode("utf-8", "replace"))


async def fetch_tweet_metadata(
    ref: TweetRef,
    proxy: Optional[str] = None,
    x_cookies_path: Optional[Path] = None,
) -> TweetData:
    """Fetch tweet metadata via FxTwitter API with yt-dlp fallback."""
    api_url = f"https://api.fxtwitter.com/{ref.handle}/status/{ref.tweet_id}"
    fx_error: Optional[Exception] = None
    try:
        async with httpx.AsyncClient(
            proxy=proxy,
            timeout=20.0,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            resp = await client.get(api_url)
            if resp.status_code == 200:
                return parse_fxtwitter_response(ref, resp.json())
            fx_error = TwitterFetchError(f"FxTwitter HTTP {resp.status_code}")
    except Exception as exc:
        fx_error = exc
        logger.warning("FxTwitter failed for %s: %s", ref.canonical_url, exc)

    # Fallback: yt-dlp dump-single-json (anonymous first, then x_cookies.txt)
    attempts: list[Optional[Path]] = [None]
    if x_cookies_path and x_cookies_path.exists():
        attempts.append(x_cookies_path)

    last_err: Optional[Exception] = fx_error
    for cookie in attempts:
        try:
            info = await _run_ytdlp_json(ref.canonical_url, proxy=proxy, cookies_path=cookie)
            handle = str(info.get("uploader_id") or ref.handle).lstrip("@")
            author_name = str(info.get("uploader") or handle)
            text = str(info.get("description") or info.get("title") or "").strip()
            thumb = info.get("thumbnail")
            return TweetData(
                tweet_id=ref.tweet_id,
                handle=handle,
                author_name=author_name,
                text=text,
                canonical_url=ref.canonical_url,
                media_source_url=ref.canonical_url,
                video_urls=[],
                thumbnail_url=str(thumb) if thumb else None,
            )
        except Exception as exc:
            last_err = exc
            logger.warning("yt-dlp metadata fallback failed (cookies=%s): %s", bool(cookie), exc)

    raise TwitterFetchError(f"无法获取推文信息 ({last_err})")


async def _download_file(client: httpx.AsyncClient, url: str, dest: Path) -> None:
    async with client.stream("GET", url) as resp:
        resp.raise_for_status()
        with dest.open("wb") as f:
            async for chunk in resp.aiter_bytes(chunk_size=1024 * 256):
                f.write(chunk)


async def _run_ytdlp_download(
    url: str,
    work_dir: Path,
    proxy: Optional[str],
    cookies_path: Optional[Path] = None,
) -> list[Path]:
    out_tmpl = str(work_dir / "ytdlp_%(autonumber)02d.%(ext)s")
    cmd = [
        "yt-dlp",
        "--no-part",
        "--no-warnings",
        "-f",
        "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format",
        "mp4",
        "-o",
        out_tmpl,
    ]
    if proxy:
        cmd.extend(["--proxy", proxy])
    if cookies_path and cookies_path.exists():
        cmd.extend(["--cookies", str(cookies_path)])
    cmd.append(url)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", "replace").strip()
        raise TwitterFetchError(f"yt-dlp 下载失败: {err[-400:]}")

    files = sorted(
        p for p in work_dir.glob("ytdlp_*")
        if p.is_file() and p.suffix.lower() in {".mp4", ".mkv", ".mov", ".webm"}
    )
    return files


async def download_tweet_media(
    tweet: TweetData,
    work_dir: Path,
    x_cookies_path: Optional[Path] = None,
    proxy: Optional[str] = None,
) -> tuple[list[Path], Optional[Path]]:
    """Download all tweet videos and thumbnail into work_dir."""
    work_dir.mkdir(parents=True, exist_ok=True)
    downloaded_videos: list[Path] = []
    cover_path: Optional[Path] = None

    async with httpx.AsyncClient(
        proxy=proxy,
        timeout=httpx.Timeout(120.0, connect=20.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Referer": "https://x.com/"},
    ) as client:
        # 1. Try direct download from FxTwitter MP4 URLs first
        if tweet.video_urls:
            direct_ok = True
            direct_files: list[Path] = []
            for idx, v_url in enumerate(tweet.video_urls, start=1):
                dest = work_dir / f"raw_{idx:02d}.mp4"
                try:
                    await _download_file(client, v_url, dest)
                    if dest.stat().st_size == 0:
                        raise TwitterFetchError("Downloaded empty file")
                    direct_files.append(dest)
                except Exception as exc:
                    logger.warning("Direct video download failed (%s): %s", v_url, exc)
                    direct_ok = False
                    break
            if direct_ok and direct_files:
                downloaded_videos = direct_files

        # 2. Fallback to yt-dlp if needed (anonymous first, then x_cookies.txt)
        if not downloaded_videos:
            attempts: list[Optional[Path]] = [None]
            if x_cookies_path and x_cookies_path.exists():
                attempts.append(x_cookies_path)

            last_err: Optional[Exception] = None
            for cookie in attempts:
                try:
                    downloaded_videos = await _run_ytdlp_download(
                        tweet.media_source_url,
                        work_dir=work_dir,
                        proxy=proxy,
                        cookies_path=cookie,
                    )
                    if downloaded_videos:
                        break
                except Exception as exc:
                    last_err = exc
                    logger.warning("yt-dlp download attempt failed (cookies=%s): %s", bool(cookie), exc)

            if not downloaded_videos:
                if last_err:
                    raise NoVideoFoundError(f"未能下载到视频 ({last_err})")
                raise NoVideoFoundError("该推文（及引用推文）不包含可下载的视频或 GIF。")

        # 3. Best-effort thumbnail download
        if tweet.thumbnail_url:
            try:
                async with client.stream("GET", tweet.thumbnail_url) as resp:
                    if resp.status_code == 200:
                        ctype = resp.headers.get("content-type", "").lower()
                        if "image" in ctype or not ctype:
                            ext = ".png" if "png" in ctype else ".jpg"
                            target = work_dir / f"cover{ext}"
                            with target.open("wb") as f:
                                async for chunk in resp.aiter_bytes(65536):
                                    f.write(chunk)
                            if target.stat().st_size > 1024:
                                cover_path = target
            except Exception as exc:
                logger.warning("Cover download skipped: %s", exc)

    return downloaded_videos, cover_path
