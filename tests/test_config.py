from pathlib import Path

from app.config import Settings
from app.partitions import format_partitions_for_prompt, get_partition_name, resolve_tid


def test_settings_from_env_and_properties(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("ALLOWED_USER_IDS", "111, 222;abc,333")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("DEFAULT_TID", "")
    monkeypatch.setenv("EXTRA_TAGS", "治愈，日常,  ")
    monkeypatch.setenv("BILI_SUBMIT", "web")
    monkeypatch.setenv("BILI_MIN_INTERVAL_SECONDS", "45")
    monkeypatch.setenv("BILI_MAX_RETRIES", "3")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TMP_DIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.local:8080")
    monkeypatch.setenv("HTTPS_PROXY", "")

    s = Settings.from_env()
    assert s.allowed_user_ids == {111, 222, 333}
    assert s.extra_tags == ["治愈", "日常"]
    assert s.default_tid == 21
    assert s.bili_submit == "web"
    assert s.bili_min_interval_seconds == 45
    assert s.bili_max_retries == 3
    assert s.proxy_url == "http://proxy.local:8080"
    assert s.db_path == tmp_path / "data" / "x2bili.db"
    assert s.bili_cookies_path == tmp_path / "data" / "cookies.json"
    assert s.x_cookies_path == tmp_path / "data" / "x_cookies.txt"


def test_settings_coerce_empty_ints():
    s = Settings(
        default_tid="",
        bili_limit="",
        bili_min_interval_seconds="",
        bili_max_retries="",
        bili_cookie_renew_hours="",
    )
    assert s.default_tid == 21
    assert s.bili_limit == 3
    assert s.bili_min_interval_seconds == 60
    assert s.bili_max_retries == 2
    assert s.bili_cookie_renew_hours == 12


def test_partitions_helpers():
    prompt = format_partitions_for_prompt()
    assert "21: 生活 - 日常" in prompt
    assert resolve_tid(201, 21) == 201
    assert resolve_tid(999999, 21) == 21
    assert resolve_tid(999999, 888888) == 138
    assert get_partition_name(21) == "生活 - 日常"
    assert get_partition_name(888888) == "分区 888888"
