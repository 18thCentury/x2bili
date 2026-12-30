import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import bili_auth
from app.bili_auth import (
    APP_SEC,
    BiliLoginError,
    create_tv_qrcode,
    get_cookie_mid,
    poll_tv_qrcode,
    renew_cookies,
    sign_tv_params,
    validate_cookies_payload,
    write_cookies_atomic,
)


def test_sign_tv_params_deterministic():
    signed = sign_tv_params({"ts": 1700000000, "local_id": "0", "appkey": "4409e2ce8ffd12b8"})
    expected_query = "appkey=4409e2ce8ffd12b8&local_id=0&ts=1700000000"
    expected_sign = hashlib.md5((expected_query + APP_SEC).encode("utf-8")).hexdigest()
    assert signed["sign"] == expected_sign


def test_validate_cookies_payload():
    valid = json.dumps(
        {
            "token_info": {
                "access_token": "abc",
                "mid": 12345,
                "refresh_token": "def",
                "expires_in": 2592000,
            },
            "cookie_info": {"cookies": []},
            "sso": [],
            "platform": "BiliTV",
        }
    ).encode("utf-8")
    ok, msg = validate_cookies_payload(valid)
    assert ok is True
    assert "12345" in msg

    ok_bad, _ = validate_cookies_payload(b'{"hello": "world"}')
    assert ok_bad is False

    ok_json, _ = validate_cookies_payload(b"not-json")
    assert ok_json is False

    ok_list, _ = validate_cookies_payload(b"[]")
    assert ok_list is False


def test_write_and_get_cookie_mid(tmp_path: Path):
    p = tmp_path / "cookies.json"
    assert get_cookie_mid(p) is None
    write_cookies_atomic(
        p,
        {
            "token_info": {"mid": 777, "access_token": "tok"},
            "cookie_info": {"cookies": []},
        },
    )
    assert get_cookie_mid(p) == 777
    p.write_text("not-json", encoding="utf-8")
    assert get_cookie_mid(p) is None


class _FakeResp:
    def __init__(self, body: dict):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


@pytest.mark.asyncio
async def test_create_tv_qrcode_and_poll_flow(tmp_path: Path, monkeypatch):
    class FakeClientGen:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def post(self, url, data=None):
            return _FakeResp(
                {
                    "code": 0,
                    "data": {
                        "auth_code": "auth123",
                        "url": "https://passport.bilibili.com/h5/auth?auth_code=auth123",
                    },
                }
            )

    monkeypatch.setattr(bili_auth.httpx, "AsyncClient", FakeClientGen)
    qr = await create_tv_qrcode(None)
    assert qr.auth_code == "auth123"
    assert qr.png_bytes.startswith(b"\x89PNG")

    # Poll: 86039 -> 86090 -> 0
    responses = iter(
        [
            {"code": 86039},
            {"code": 86090},
            {
                "code": 0,
                "data": {
                    "token_info": {"mid": 888, "access_token": "xyz"},
                    "cookie_info": {"cookies": []},
                },
            },
        ]
    )

    class FakeClientPoll:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def post(self, url, data=None):
            return _FakeResp(next(responses))

    statuses = []

    async def on_status(s: str):
        statuses.append(s)

    monkeypatch.setattr(bili_auth.httpx, "AsyncClient", FakeClientPoll)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))

    cookies_path = tmp_path / "cookies.json"
    data = await poll_tv_qrcode("auth123", cookies_path, on_status=on_status, timeout=30)
    assert data["platform"] == "BiliTV"
    assert statuses == ["scanned"]
    assert get_cookie_mid(cookies_path) == 888

    # Expired QR
    class FakeClientExpired:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

        async def post(self, url, data=None):
            return _FakeResp({"code": 86038})

    monkeypatch.setattr(bili_auth.httpx, "AsyncClient", FakeClientExpired)
    with pytest.raises(BiliLoginError, match="过期"):
        await poll_tv_qrcode("auth123", cookies_path, timeout=30)


@pytest.mark.asyncio
async def test_renew_cookies(tmp_path: Path, monkeypatch):
    missing = tmp_path / "missing.json"
    ok, msg = await renew_cookies(missing)
    assert ok is False and "缺少" in msg

    cfile = tmp_path / "cookies.json"
    cfile.write_text("{}", encoding="utf-8")

    class FakeProc:
        def __init__(self, rc: int, out: bytes):
            self.returncode = rc
            self._out = out

        async def communicate(self):
            return self._out, b""

    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        AsyncMock(return_value=FakeProc(0, b"renew ok")),
    )
    ok, msg = await renew_cookies(cfile, proxy="http://p:1")
    assert ok is True and "renew ok" in msg

    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        AsyncMock(return_value=FakeProc(1, b"expired")),
    )
    ok, msg = await renew_cookies(cfile)
    assert ok is False and "expired" in msg
