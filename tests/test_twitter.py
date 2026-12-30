import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import twitter
from app.twitter import (
    NoVideoFoundError,
    TweetData,
    TweetRef,
    download_tweet_media,
    extract_tweet_refs,
    fetch_tweet_metadata,
    parse_fxtwitter_response,
)


def test_extract_tweet_refs_single_and_share_text():
    text = "快来看这个视频 https://mobile.twitter.com/nasa/status/1234567890123456789?s=20&t=abc 太震撼了"
    refs = extract_tweet_refs(text)
    assert len(refs) == 1
    assert refs[0].handle == "nasa"
    assert refs[0].tweet_id == "1234567890123456789"
    assert refs[0].canonical_url == "https://x.com/nasa/status/1234567890123456789"


def test_extract_tweet_refs_multiple_and_dedup():
    text = (
        "https://x.com/user_a/status/111111111111111111\n"
        "https://vxtwitter.com/user_a/status/111111111111111111?s=46\n"
        "https://fxtwitter.com/user_b/status/222222222222222222\n"
        "https://fixupx.com/user_c/status/333333333333333333"
    )
    refs = extract_tweet_refs(text)
    assert [r.tweet_id for r in refs] == [
        "111111111111111111",
        "222222222222222222",
        "333333333333333333",
    ]


def test_parse_fxtwitter_multi_video_and_best_bitrate():
    ref = TweetRef(handle="demo", tweet_id="100")
    payload = {
        "tweet": {
            "id": "100",
            "text": "Two clips!",
            "author": {"name": "Demo Author", "screen_name": "demo"},
            "media": {
                "videos": [
                    {
                        "type": "video",
                        "thumbnail_url": "https://pbs.twimg.com/thumb1.jpg",
                        "variants": [
                            {"content_type": "video/mp4", "bitrate": 800000, "url": "https://v/low.mp4"},
                            {"content_type": "application/x-mpegURL", "url": "https://v/playlist.m3u8"},
                            {"content_type": "video/mp4", "bitrate": 2176000, "url": "https://v/high.mp4"},
                        ],
                    },
                    {
                        "type": "gif",
                        "url": "https://v/clip2.mp4",
                    },
                ]
            },
        }
    }
    data = parse_fxtwitter_response(ref, payload)
    assert data.video_urls == ["https://v/high.mp4", "https://v/clip2.mp4"]
    assert data.thumbnail_url == "https://pbs.twimg.com/thumb1.jpg"
    assert data.used_quote_media is False


def test_parse_fxtwitter_quote_tweet_fallback():
    ref = TweetRef(handle="commenter", tweet_id="200")
    payload = {
        "tweet": {
            "id": "200",
            "text": "Look at this!",
            "author": {"name": "Commenter", "screen_name": "commenter"},
            "quote": {
                "id": "199",
                "text": "Original video tweet",
                "author": {"name": "Creator", "screen_name": "creator"},
                "url": "https://x.com/creator/status/199",
                "media": {
                    "videos": [
                        {
                            "type": "video",
                            "url": "https://v/quoted.mp4",
                            "thumbnail_url": "https://pbs.twimg.com/qthumb.jpg",
                        }
                    ]
                },
            },
        }
    }
    data = parse_fxtwitter_response(ref, payload)
    assert data.used_quote_media is True
    assert data.video_urls == ["https://v/quoted.mp4"]
    assert data.media_source_url == "https://x.com/creator/status/199"
    assert data.quoted_author_handle == "creator"
    assert data.quoted_text == "Original video tweet"
    assert data.thumbnail_url == "https://pbs.twimg.com/qthumb.jpg"


@pytest.mark.asyncio
async def test_fetch_tweet_metadata_fx_and_ytdlp_fallback(monkeypatch):
    ref = TweetRef(handle="demo", tweet_id="300")

    class FakeResp200:
        status_code = 200

        def json(self):
            return {
                "tweet": {
                    "id": "300",
                    "text": "hi",
                    "author": {"name": "Demo", "screen_name": "demo"},
                    "media": {"videos": [{"type": "video", "url": "https://v/a.mp4"}]},
                }
            }

    class FakeClient200:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def get(self, url):
            return FakeResp200()

    monkeypatch.setattr(twitter.httpx, "AsyncClient", FakeClient200)
    data = await fetch_tweet_metadata(ref)
    assert data.video_urls == ["https://v/a.mp4"]

    # FxTwitter 404 -> yt-dlp fallback
    class FakeResp404:
        status_code = 404

    class FakeClient404:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def get(self, url):
            return FakeResp404()

    class FakeProc:
        returncode = 0

        async def communicate(self):
            payload = {
                "uploader_id": "@demo",
                "uploader": "Demo Name",
                "description": "from ytdlp",
                "thumbnail": "https://img/t.jpg",
            }
            return json.dumps(payload).encode("utf-8"), b""

    monkeypatch.setattr(twitter.httpx, "AsyncClient", FakeClient404)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=FakeProc()))
    fallback = await fetch_tweet_metadata(ref)
    assert fallback.text == "from ytdlp"
    assert fallback.thumbnail_url == "https://img/t.jpg"


@pytest.mark.asyncio
async def test_download_tweet_media_direct_and_cover(tmp_path: Path, monkeypatch):
    tweet = TweetData(
        tweet_id="400",
        handle="demo",
        author_name="Demo",
        text="clip",
        canonical_url="https://x.com/demo/status/400",
        media_source_url="https://x.com/demo/status/400",
        video_urls=["https://v/clip.mp4"],
        thumbnail_url="https://img/cover.jpg",
    )

    class FakeStream:
        def __init__(self, data: bytes, ctype: str):
            self.status_code = 200
            self.headers = {"content-type": ctype}
            self._data = data

        def raise_for_status(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def aiter_bytes(self, chunk_size=65536):
            yield self._data

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        def stream(self, method, url):
            if "cover" in url:
                return FakeStream(b"x" * 2048, "image/jpeg")
            return FakeStream(b"mp4bytes", "video/mp4")

    monkeypatch.setattr(twitter.httpx, "AsyncClient", FakeClient)
    videos, cover = await download_tweet_media(tweet, tmp_path / "work")
    assert len(videos) == 1 and videos[0].exists()
    assert cover is not None and cover.name == "cover.jpg"

    # Empty tweet with failing yt-dlp raises NoVideoFoundError
    empty_tweet = TweetData(
        tweet_id="401",
        handle="demo",
        author_name="Demo",
        text="text only",
        canonical_url="https://x.com/demo/status/401",
        media_source_url="https://x.com/demo/status/401",
    )

    class FakeFailProc:
        returncode = 1

        async def communicate(self):
            return b"", b"No video could be found"

    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=FakeFailProc()))
    with pytest.raises(NoVideoFoundError):
        await download_tweet_media(empty_tweet, tmp_path / "work2")
