import pytest

from app import translator
from app.config import Settings
from app.translator import (
    GeminiOutput,
    format_bili_metadata,
    generate_bili_metadata,
    parse_google_translate_response,
)
from app.twitter import TweetData


def test_format_bili_metadata_english_and_quote():
    tweet = TweetData(
        tweet_id="123",
        handle="alice",
        author_name="Alice",
        text="Amazing rocket launch!",
        canonical_url="https://x.com/alice/status/123",
        media_source_url="https://x.com/bob/status/122",
        quoted_author_name="Bob",
        quoted_author_handle="bob",
        quoted_text="Watch live now",
        quoted_url="https://x.com/bob/status/122",
        used_quote_media=True,
    )
    ai_out = GeminiOutput(
        title="超震撼的火箭发射瞬间\n第二行",
        translated_text="太震撼的火箭发射！",
        translated_quoted_text="现在观看直播",
        is_original_chinese=False,
        tid=201,
        tags=["火箭", "航天", "火箭", "SpaceX,发射"],
    )
    meta = format_bili_metadata(tweet, ai_out, default_tid=138, extra_tags=["X搬运", "航天"])
    assert "\n" not in meta.title
    assert len(meta.title) <= 80
    assert "【译文】" in meta.desc
    assert "【原文】" in meta.desc
    assert "【引用推文】" in meta.desc
    assert "https://x.com/alice/status/123" in meta.desc
    assert "https://x.com/bob/status/122" in meta.desc
    assert meta.tid == 201
    assert meta.tags == ["火箭", "航天", "SpaceX 发射", "X搬运"]


def test_format_bili_metadata_chinese_no_duplicate_and_clamping():
    long_text = "测试" * 1200
    tweet = TweetData(
        tweet_id="999",
        handle="charlie",
        author_name="Charlie",
        text=long_text,
        canonical_url="https://x.com/charlie/status/999",
        media_source_url="https://x.com/charlie/status/999",
    )
    ai_out = GeminiOutput(
        title="字" * 120,
        translated_text=long_text,
        translated_quoted_text="",
        is_original_chinese=True,
        tid=999999,  # invalid tid -> fallback
        tags=[],
    )
    meta = format_bili_metadata(tweet, ai_out, default_tid=138, extra_tags=[])
    assert len(meta.title) == 80
    assert len(meta.desc) <= 2000
    assert "【原文】" not in meta.desc
    assert meta.tid == 138
    assert meta.tags == ["X视频", "搬运"]


def test_parse_google_translate_response_multi_segment():
    en_payload = [
        [
            ["清晨的咖啡", "Morning coffee ", None, None, 1],
            ["真治愈。", "is so healing.", None, None, 1],
        ],
        None,
        "en",
    ]
    text, lang = parse_google_translate_response(en_payload)
    assert text == "清晨的咖啡真治愈。"
    assert lang == "en"

    zh_payload = [[["你好世界", "你好世界", None, None, 1]], None, "zh-CN"]
    text2, lang2 = parse_google_translate_response(zh_payload)
    assert text2 == "你好世界"
    assert lang2 == "zh-CN"


@pytest.mark.asyncio
async def test_generate_bili_metadata_falls_back_to_google_translate(monkeypatch):
    async def fake_gt(text: str, proxy: str | None = None) -> tuple[str, str]:
        if "Morning" in text:
            return "阳光窗边的清晨咖啡", "en"
        if "Quoted" in text:
            return "被引用的文字", "en"
        return "", ""

    monkeypatch.setattr(translator, "google_translate_zh", fake_gt)

    tweet = TweetData(
        tweet_id="555",
        handle="healing",
        author_name="Healing Daily",
        text="Morning coffee by the sunny window.",
        canonical_url="https://x.com/healing/status/555",
        media_source_url="https://x.com/healing/status/555",
        quoted_author_name="Other",
        quoted_author_handle="other",
        quoted_text="Quoted line",
        quoted_url="https://x.com/other/status/554",
    )
    settings = Settings(gemini_api_key="", default_tid=21)
    meta = await generate_bili_metadata(tweet, settings)
    assert meta.title == "阳光窗边的清晨咖啡"
    assert "阳光窗边的清晨咖啡" in meta.desc
    assert "Morning coffee by the sunny window." in meta.desc
    assert "被引用的文字" in meta.desc
    assert meta.tid == 21
    assert meta.tags == ["X视频", "搬运"]
