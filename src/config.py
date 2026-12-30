"""Configuration loader for channel_reporter."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(dotenv_path: Path | None = None, override: bool = False) -> bool:
        """Minimal .env fallback parser when python-dotenv is not yet installed."""
        path = dotenv_path or (Path(__file__).resolve().parent.parent / ".env")
        if not path.exists():
            return False
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if override or key not in os.environ:
                os.environ[key] = val
        return True

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config" / "channels.json"
DEFAULT_DB_PATH = BASE_DIR / "data" / "history.db"
DEFAULT_TOKENS_DIR = BASE_DIR / "tokens"
DEFAULT_CLIENT_SECRET_PATH = BASE_DIR / "config" / "client_secret.json"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


@dataclass(frozen=True)
class ChannelConfig:
    slug: str
    name: str
    niche: str
    aliases: list[str] = field(default_factory=list)
    youtube_url: str = ""
    youtube_channel_id: str = ""
    youtube_handle: str = ""
    youtube_title_suffix: str = ""
    split_youtube_formats: bool = False
    tiktok_url: str = ""
    tiktok_slot: str = ""
    tiktok_display_name: str = ""
    tiktok_handle: str = ""
    tiktok_caption_suffix: str = ""
    tiktok_status: str = ""
    youtube_token_path: Path = field(default_factory=Path)
    tiktok_token_path: Path = field(default_factory=Path)
    tiktok_csv_dir: Path = field(default_factory=Path)
    enabled: bool = True


@dataclass(frozen=True)
class AppSettings:
    gemini_api_key: str
    gemini_model: str
    tg_bot_token: str
    tg_chat_id: str
    tiktok_client_key: str
    tiktok_client_secret: str
    tiktok_redirect_uri: str
    db_path: Path
    tokens_dir: Path
    yt_client_secret_path: Path
    timezone: str


def resolve_path(raw_path: str | Path) -> Path:
    """Resolve a path relative to channel_reporter root if not absolute."""
    p = Path(raw_path)
    return p if p.is_absolute() else (BASE_DIR / p).resolve()


def load_settings(env_file: Path | None = None) -> AppSettings:
    """Load environment variables from .env without hardcoding secrets."""
    target_env = env_file or (BASE_DIR / ".env")
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=False)
    else:
        load_dotenv(override=False)

    db_raw = os.getenv("HISTORY_DB_PATH", str(DEFAULT_DB_PATH)).strip() or str(DEFAULT_DB_PATH)
    tokens_raw = os.getenv("TOKENS_DIR", str(DEFAULT_TOKENS_DIR)).strip() or str(DEFAULT_TOKENS_DIR)
    secret_raw = (
        os.getenv("YT_CLIENT_SECRET_PATH", str(DEFAULT_CLIENT_SECRET_PATH)).strip()
        or str(DEFAULT_CLIENT_SECRET_PATH)
    )

    return AppSettings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL,
        tg_bot_token=os.getenv("TG_BOT_TOKEN", "").strip(),
        tg_chat_id=os.getenv("TG_CHAT_ID", "").strip(),
        tiktok_client_key=os.getenv("TIKTOK_CLIENT_KEY", "").strip(),
        tiktok_client_secret=os.getenv("TIKTOK_CLIENT_SECRET", "").strip(),
        tiktok_redirect_uri=(
            os.getenv("TIKTOK_REDIRECT_URI", "http://localhost:8765/callback").strip()
            or "http://localhost:8765/callback"
        ),
        db_path=resolve_path(db_raw),
        tokens_dir=resolve_path(tokens_raw),
        yt_client_secret_path=resolve_path(secret_raw),
        timezone=os.getenv("REPORT_TIMEZONE", "Asia/Ho_Chi_Minh").strip() or "Asia/Ho_Chi_Minh",
    )


def load_channels(config_path: Path | None = None) -> list[ChannelConfig]:
    """Load channel definitions from config/channels.json."""
    path = config_path or CONFIG_PATH
    if not path.exists():
        raise FileNotFoundError(f"Channel config not found: {path}")

    raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    channels: list[ChannelConfig] = []
    for item in raw.get("channels", []):
        slug = str(item["slug"]).strip()
        aliases = [str(a).strip() for a in item.get("aliases", []) if str(a).strip()]
        if slug not in aliases:
            aliases.insert(0, slug)
        channels.append(
            ChannelConfig(
                slug=slug,
                name=str(item["name"]).strip(),
                niche=str(item.get("niche", "")).strip(),
                aliases=aliases,
                youtube_url=str(item.get("youtube_url", "")).strip(),
                youtube_channel_id=str(item.get("youtube_channel_id", "")).strip(),
                youtube_handle=str(item.get("youtube_handle", "")).strip(),
                youtube_title_suffix=str(item.get("youtube_title_suffix", "")),
                split_youtube_formats=bool(item.get("split_youtube_formats", False)),
                tiktok_url=str(item.get("tiktok_url", "")).strip(),
                tiktok_slot=str(item.get("tiktok_slot", "")).strip(),
                tiktok_display_name=str(item.get("tiktok_display_name", "")).strip(),
                tiktok_handle=str(item.get("tiktok_handle", "")).strip(),
                tiktok_caption_suffix=str(item.get("tiktok_caption_suffix", "")),
                tiktok_status=str(item.get("tiktok_status", "")).strip(),
                youtube_token_path=resolve_path(item.get("youtube_token_path", f"tokens/token_{slug}.json")),
                tiktok_token_path=resolve_path(item.get("tiktok_token_path", f"tokens/tiktok_token_{slug}.json")),
                tiktok_csv_dir=resolve_path(item.get("tiktok_csv_dir", f"inbox_stats/tiktok/{slug}")),
                enabled=bool(item.get("enabled", True)),
            )
        )
    return channels
