from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional
from urllib.parse import urlencode

import httpx
import qrcode

logger = logging.getLogger(__name__)

# Bilibili Android TV (云视听小电视) OAuth credentials — matches biliup v1.5.1
APP_KEY = "4409e2ce8ffd12b8"
APP_SEC = "59b43e04ad6965f34319062b478f83dd"

TV_QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-tv-login/qrcode/auth_code"
TV_QR_POLL_URL = "https://passport.bilibili.com/x/passport-tv-login/qrcode/poll"

BILI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}


@dataclass(frozen=True)
class QRSession:
    auth_code: str
    url: str
    png_bytes: bytes


class BiliLoginError(RuntimeError):
    """Error during Bilibili QR code login flow."""


def sign_tv_params(params: dict[str, str | int]) -> dict[str, str]:
    """Sign parameters with Bilibili TV appkey/appsec using sorted MD5."""
    items = sorted((str(k), str(v)) for k, v in params.items())
    query = urlencode(items)
    sign = hashlib.md5((query + APP_SEC).encode("utf-8")).hexdigest()
    signed = {k: v for k, v in items}
    signed["sign"] = sign
    return signed


def _render_qr_png(url: str) -> bytes:
    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def write_cookies_atomic(cookies_path: Path, data: dict) -> None:
    cookies_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cookies_path.with_suffix(".json.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, cookies_path)


def validate_cookies_payload(raw_bytes: bytes) -> tuple[bool, str]:
    """Validate that raw bytes match biliup LoginInfo cookies.json structure."""
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        return False, f"JSON 解析失败: {exc}"

    if not isinstance(data, dict):
        return False, "顶层必须是 JSON 对象"
    if not isinstance(data.get("token_info"), dict):
        return False, "缺少 token_info 字段（请确认是 biliup 格式的 cookies.json）"
    if not isinstance(data.get("cookie_info"), dict):
        return False, "缺少 cookie_info 字段（请确认是 biliup 格式的 cookies.json）"
    token_info = data["token_info"]
    if not token_info.get("access_token") or not token_info.get("mid"):
        return False, "token_info 中缺少 access_token 或 mid"
    return True, f"验证通过（UID: {token_info['mid']}）"


def get_cookie_mid(cookies_path: Path) -> Optional[int]:
    if not cookies_path.exists():
        return None
    try:
        data = json.loads(cookies_path.read_text(encoding="utf-8"))
        mid = data.get("token_info", {}).get("mid")
        return int(mid) if mid is not None else None
    except Exception:
        return None


async def create_tv_qrcode(proxy: Optional[str] = None) -> QRSession:
    """Request a Bilibili TV login QR code and return its PNG image bytes."""
    form = sign_tv_params(
        {
            "appkey": APP_KEY,
            "local_id": "0",
            "ts": int(time.time()),
        }
    )
    async with httpx.AsyncClient(proxy=proxy, headers=BILI_HEADERS, timeout=20.0) as client:
        resp = await client.post(TV_QR_GENERATE_URL, data=form)
        resp.raise_for_status()
        body = resp.json()

    if body.get("code") != 0:
        raise BiliLoginError(f"获取二维码失败: code={body.get('code')} msg={body.get('message')}")
    data = body.get("data") or {}
    auth_code = str(data.get("auth_code") or "")
    url = str(data.get("url") or "")
    if not auth_code or not url:
        raise BiliLoginError("B站返回的二维码数据不完整")

    png_bytes = _render_qr_png(url)
    return QRSession(auth_code=auth_code, url=url, png_bytes=png_bytes)


async def poll_tv_qrcode(
    auth_code: str,
    cookies_path: Path,
    on_status: Optional[Callable[[str], Awaitable[None]]] = None,
    timeout: int = 180,
    proxy: Optional[str] = None,
) -> dict:
    """Poll Bilibili TV login status and save cookies.json upon confirmation."""
    deadline = time.monotonic() + timeout
    notified_scanned = False

    async with httpx.AsyncClient(proxy=proxy, headers=BILI_HEADERS, timeout=20.0) as client:
        while time.monotonic() < deadline:
            await asyncio.sleep(2.0)
            form = sign_tv_params(
                {
                    "appkey": APP_KEY,
                    "auth_code": auth_code,
                    "local_id": "0",
                    "ts": int(time.time()),
                }
            )
            try:
                resp = await client.post(TV_QR_POLL_URL, data=form)
                resp.raise_for_status()
                body = resp.json()
            except Exception as exc:
                logger.warning("QR poll transient error: %s", exc)
                continue

            code = int(body.get("code", -1))
            if code == 0:
                data = body.get("data") or {}
                data["platform"] = "BiliTV"
                ok, msg = validate_cookies_payload(json.dumps(data).encode("utf-8"))
                if not ok:
                    raise BiliLoginError(f"登录返回凭证异常: {msg}")
                write_cookies_atomic(cookies_path, data)
                return data
            elif code == 86039:
                # Waiting for scan
                continue
            elif code == 86090:
                if not notified_scanned and on_status is not None:
                    notified_scanned = True
                    await on_status("scanned")
                continue
            elif code == 86038:
                raise BiliLoginError("二维码已过期，请重新发送 /login 获取")
            else:
                raise BiliLoginError(f"登录失败: code={code} msg={body.get('message')}")

    raise BiliLoginError("扫码超时（3分钟），请重新发送 /login 获取二维码")


async def renew_cookies(cookies_path: Path, proxy: Optional[str] = None) -> tuple[bool, str]:
    """Verify and refresh Bilibili cookies via `biliup -u <path> renew`."""
    if not cookies_path.exists():
        return False, "尚未登录（缺少 cookies.json）"

    cmd = ["biliup", "-u", str(cookies_path)]
    if proxy:
        cmd.extend(["-p", proxy])
    cmd.append("renew")

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60.0)
    except FileNotFoundError:
        return False, "未找到 biliup 可执行文件"
    except asyncio.TimeoutError:
        return False, "biliup renew 执行超时"

    output = (stdout.decode("utf-8", "replace") + "\n" + stderr.decode("utf-8", "replace")).strip()
    if proc.returncode == 0:
        return True, output[-300:] if output else "登录态有效"
    return False, output[-400:] if output else f"退出码 {proc.returncode}"
