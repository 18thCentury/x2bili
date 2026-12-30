from pathlib import Path
from typing import Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    telegram_bot_token: str = ""
    allowed_user_ids_raw: str = ""
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"

    default_tid: int = 21
    extra_tags_raw: str = ""

    bili_line: str = ""
    bili_limit: int = 3
    bili_submit: str = "web"
    bili_min_interval_seconds: int = 60
    bili_max_retries: int = 2
    bili_cookie_renew_hours: int = 12

    data_dir: Path = Path("/app/data")
    tmp_dir: Path = Path("/app/tmp")

    http_proxy: str = ""
    https_proxy: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        import os

        return cls(
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            allowed_user_ids_raw=os.getenv("ALLOWED_USER_IDS", ""),
            gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
            default_tid=int(os.getenv("DEFAULT_TID", "21") or "21"),
            extra_tags_raw=os.getenv("EXTRA_TAGS", ""),
            bili_line=os.getenv("BILI_LINE", "").strip(),
            bili_limit=int(os.getenv("BILI_LIMIT", "3") or "3"),
            bili_submit=os.getenv("BILI_SUBMIT", "web").strip(),
            bili_min_interval_seconds=int(os.getenv("BILI_MIN_INTERVAL_SECONDS", "60") or "60"),
            bili_max_retries=int(os.getenv("BILI_MAX_RETRIES", "2") or "2"),
            bili_cookie_renew_hours=int(os.getenv("BILI_COOKIE_RENEW_HOURS", "12") or "12"),
            data_dir=Path(os.getenv("DATA_DIR", "/app/data")),
            tmp_dir=Path(os.getenv("TMP_DIR", "/app/tmp")),
            http_proxy=os.getenv("HTTP_PROXY", "").strip(),
            https_proxy=os.getenv("HTTPS_PROXY", "").strip(),
        )

    @field_validator(
        "default_tid",
        "bili_limit",
        "bili_min_interval_seconds",
        "bili_max_retries",
        "bili_cookie_renew_hours",
        mode="before",
    )
    @classmethod
    def _coerce_int(cls, v: object, info) -> int:
        if v is None or v == "":
            defaults = {
                "default_tid": 21,
                "bili_limit": 3,
                "bili_min_interval_seconds": 60,
                "bili_max_retries": 2,
                "bili_cookie_renew_hours": 12,
            }
            return defaults.get(info.field_name, 0)
        return int(v)

    @property
    def allowed_user_ids(self) -> set[int]:
        ids: set[int] = set()
        for part in self.allowed_user_ids_raw.replace(";", ",").split(","):
            s = part.strip()
            if s.isdigit():
                ids.add(int(s))
        return ids

    @property
    def extra_tags(self) -> list[str]:
        tags: list[str] = []
        for part in self.extra_tags_raw.replace("，", ",").split(","):
            s = part.strip()
            if s:
                tags.append(s)
        return tags

    @property
    def db_path(self) -> Path:
        return self.data_dir / "x2bili.db"

    @property
    def bili_cookies_path(self) -> Path:
        return self.data_dir / "cookies.json"

    @property
    def x_cookies_path(self) -> Path:
        return self.data_dir / "x_cookies.txt"

    @property
    def proxy_url(self) -> Optional[str]:
        return self.https_proxy or self.http_proxy or None
