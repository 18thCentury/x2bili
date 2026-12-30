from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import httpx
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from app.config import Settings
from app.partitions import format_partitions_for_prompt, resolve_tid
from app.twitter import TweetData

logger = logging.getLogger(__name__)

GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"


class GeminiOutput(BaseModel):
    title: str = Field(description="自然通顺的中文短标题，不超过80字，不含换行符")
    translated_text: str = Field(default="", description="原推正文的准确中文翻译；若无正文则为空")
    translated_quoted_text: str = Field(
        default="", description="被引用推文正文的准确中文翻译；若无引用则为空"
    )
    is_original_chinese: bool = Field(
        default=False, description="原推正文（及引用正文）本身是否主要为中文"
    )
    tid: int = Field(description="从给定列表中选择的最匹配 B站分区数字 ID")
    tags: list[str] = Field(description="3 到 6 个简短中文标签，不含逗号")


@dataclass
class BiliMetadata:
    title: str
    desc: str
    tid: int
    tags: list[str]
    source_url: str


def _clean_single_line(text: str, max_len: int) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _build_tags(ai_tags: list[str], extra_tags: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in list(ai_tags) + list(extra_tags):
        tag = raw.replace(",", " ").replace("，", " ").strip()
        if not tag:
            continue
        if len(tag) > 20:
            tag = tag[:20].strip()
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(tag)
        if len(result) >= 10:
            break
    if not result:
        return ["X视频", "搬运"]
    return result


def format_bili_metadata(
    tweet: TweetData,
    ai_output: GeminiOutput,
    default_tid: int,
    extra_tags: list[str],
) -> BiliMetadata:
    fallback_title = f"@{tweet.handle} 的X视频"
    title = _clean_single_line(ai_output.title, 80) or _clean_single_line(fallback_title, 80)

    parts: list[str] = []

    main_tr = (ai_output.translated_text or "").strip()
    main_orig = (tweet.text or "").strip()
    if main_tr:
        parts.append(f"【译文】\n{main_tr}")
    if main_orig and not ai_output.is_original_chinese and main_orig != main_tr:
        parts.append(f"【原文】\n{main_orig}")
    elif main_orig and not main_tr:
        parts.append(f"【原文】\n{main_orig}")

    q_orig = (tweet.quoted_text or "").strip()
    q_tr = (ai_output.translated_quoted_text or "").strip()
    if q_orig or q_tr:
        q_author = ""
        if tweet.quoted_author_name and tweet.quoted_author_handle:
            q_author = f"{tweet.quoted_author_name} (@{tweet.quoted_author_handle})"
        elif tweet.quoted_author_handle:
            q_author = f"@{tweet.quoted_author_handle}"

        q_lines: list[str] = ["【引用推文】" + (f" {q_author}" if q_author else "")]
        if q_tr:
            q_lines.append(f"译文：{q_tr}")
        if q_orig and not ai_output.is_original_chinese and q_orig != q_tr:
            q_lines.append(f"原文：{q_orig}")
        elif q_orig and not q_tr:
            q_lines.append(f"原文：{q_orig}")
        if tweet.quoted_url:
            q_lines.append(f"链接：{tweet.quoted_url}")
        parts.append("\n".join(q_lines))

    author_line = f"原作者：{tweet.author_name} (@{tweet.handle})"
    link_lines = [author_line, f"原推链接：{tweet.canonical_url}"]
    if tweet.used_quote_media and tweet.quoted_url and tweet.quoted_url != tweet.canonical_url:
        link_lines.append(f"视频出处：{tweet.quoted_url}")
    parts.append("\n".join(link_lines))

    desc = "\n\n".join(p for p in parts if p).strip()
    if len(desc) > 1900:
        desc = desc[:1895].rstrip() + "…\n" + f"原推链接：{tweet.canonical_url}"
        if len(desc) > 2000:
            desc = desc[:2000]

    tid = resolve_tid(ai_output.tid, default_tid)
    tags = _build_tags(ai_output.tags, extra_tags)
    source_url = tweet.canonical_url[:200]

    return BiliMetadata(
        title=title,
        desc=desc,
        tid=tid,
        tags=tags,
        source_url=source_url,
    )


def _build_prompt(tweet: TweetData) -> str:
    quoted_block = "无"
    if tweet.quoted_text or tweet.quoted_author_handle:
        quoted_block = (
            f"作者：{tweet.quoted_author_name or ''} (@{tweet.quoted_author_handle or ''})\n"
            f"内容：{tweet.quoted_text or '（无文字）'}"
        )

    return (
        "你是一位专业的 B站视频搬运编辑。请根据以下 X (Twitter) 推文信息完成翻译和投稿元数据生成：\n"
        "1. 将原推正文翻译为自然、准确的简体中文（如无正文留空）。\n"
        "2. 如有引用推文正文，同样翻译为自然、准确的简体中文。\n"
        "3. 如果原文主要已经是中文，请将 is_original_chinese 设为 true。\n"
        "4. 生成一个吸引人但不标题党的自然中文短标题（不超过 60 字，严禁换行）。如果推文没有文字，可根据作者名生成简短标题。\n"
        "5. 从下方给定的 B站分区 ID 列表中选择一个最合适的 tid。\n"
        "6. 生成 3 到 6 个简短中文标签 tags（不要包含逗号或 # 号）。\n\n"
        f"原作者：{tweet.author_name} (@{tweet.handle})\n"
        f"原推正文：\n{tweet.text or '（无文字）'}\n\n"
        f"引用推文：\n{quoted_block}\n\n"
        "可选 B站分区列表：\n"
        f"{format_partitions_for_prompt()}\n"
    )


def parse_google_translate_response(payload: object) -> tuple[str, str]:
    """Parse Google Translate free endpoint JSON into (translated_text, detected_lang)."""
    if not isinstance(payload, list) or not payload:
        raise ValueError("Unexpected Google Translate response format")
    segments = payload[0]
    translated_parts: list[str] = []
    if isinstance(segments, list):
        for seg in segments:
            if isinstance(seg, list) and seg and seg[0]:
                translated_parts.append(str(seg[0]))
    detected_lang = ""
    if len(payload) > 2 and isinstance(payload[2], str):
        detected_lang = payload[2]
    return "".join(translated_parts).strip(), detected_lang


async def google_translate_zh(text: str, proxy: str | None = None) -> tuple[str, str]:
    """Translate text into Simplified Chinese via Google Translate's public endpoint."""
    cleaned = (text or "").strip()
    if not cleaned:
        return "", ""
    params = {
        "client": "gtx",
        "sl": "auto",
        "tl": "zh-CN",
        "dt": "t",
        "q": cleaned,
    }
    async with httpx.AsyncClient(proxy=proxy, timeout=15.0) as client:
        resp = await client.get(GOOGLE_TRANSLATE_URL, params=params)
        resp.raise_for_status()
        return parse_google_translate_response(resp.json())


async def _fallback_via_google_translate(tweet: TweetData, settings: Settings) -> GeminiOutput:
    translated_text = ""
    translated_quoted_text = ""
    detected_lang = ""

    if (tweet.text or "").strip():
        try:
            translated_text, detected_lang = await google_translate_zh(
                tweet.text, proxy=settings.proxy_url
            )
        except Exception as exc:
            logger.warning("Google Translate fallback failed for main text: %s", exc)

    if (tweet.quoted_text or "").strip():
        try:
            translated_quoted_text, q_lang = await google_translate_zh(
                tweet.quoted_text, proxy=settings.proxy_url
            )
            if not detected_lang:
                detected_lang = q_lang
        except Exception as exc:
            logger.warning("Google Translate fallback failed for quoted text: %s", exc)

    is_chinese = detected_lang.lower().startswith("zh")
    raw_title = (
        translated_text
        or translated_quoted_text
        or (tweet.text or "").strip()
        or f"@{tweet.handle} 的X视频"
    )
    return GeminiOutput(
        title=_clean_single_line(raw_title, 60),
        translated_text=translated_text,
        translated_quoted_text=translated_quoted_text,
        is_original_chinese=is_chinese,
        tid=settings.default_tid,
        tags=["X视频", "搬运"],
    )


async def generate_bili_metadata(tweet: TweetData, settings: Settings) -> BiliMetadata:
    """Use Google Gemini API to translate tweet text and generate Bilibili title/tid/tags.

    Falls back to Google Translate when GEMINI_API_KEY is unset or Gemini fails.
    """
    if not settings.gemini_api_key:
        logger.warning("GEMINI_API_KEY not configured, falling back to Google Translate.")
        ai_out = await _fallback_via_google_translate(tweet, settings)
        return format_bili_metadata(tweet, ai_out, settings.default_tid, settings.extra_tags)

    prompt = _build_prompt(tweet)
    http_options = types.HttpOptions()
    client = genai.Client(api_key=settings.gemini_api_key, http_options=http_options)

    try:
        response = await client.aio.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=GeminiOutput,
                temperature=0.3,
            ),
        )
        parsed = response.parsed
        if isinstance(parsed, GeminiOutput):
            ai_out = parsed
        elif response.text:
            ai_out = GeminiOutput.model_validate_json(response.text)
        else:
            raise ValueError("Empty Gemini response")
    except Exception as exc:
        logger.warning("Gemini API failed (%s), falling back to Google Translate.", exc)
        ai_out = await _fallback_via_google_translate(tweet, settings)

    return format_bili_metadata(tweet, ai_out, settings.default_tid, settings.extra_tags)
