"""TikTok Studio CSV parser supporting flexible English & Vietnamese column headers."""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import BASE_DIR, ChannelConfig

logger = logging.getLogger(__name__)

SHARED_TIKTOK_INBOX = BASE_DIR / "inbox_stats" / "tiktok"
LAST_UPDATED_PATH = SHARED_TIKTOK_INBOX / "last_updated.json"

# Canonical field -> candidate normalized header tokens (substring or exact match)
COLUMN_ALIASES: dict[str, list[str]] = {
    "title": [
        "video title",
        "title",
        "caption",
        "description",
        "tieu de",
        "mo ta",
        "ten video",
    ],
    "video_id": [
        "video id",
        "video link",
        "link",
        "url",
        "id video",
        "duong dan",
    ],
    "published_at": [
        "post time",
        "publish time",
        "date",
        "posted",
        "thoi gian dang",
        "ngay dang",
    ],
    "views": [
        "video views",
        "total views",
        "views",
        "luot xem",
        "so luot xem",
    ],
    "likes": [
        "likes",
        "total likes",
        "luot thich",
        "so luot thich",
    ],
    "comments": [
        "comments",
        "total comments",
        "binh luan",
        "so binh luan",
    ],
    "shares": [
        "shares",
        "total shares",
        "luot chia se",
        "chia se",
    ],
    "retention": [
        "watched full video",
        "full video watched",
        "completion rate",
        "retention",
        "average view percentage",
        "ty le xem het",
        "ti le xem het",
        "xem het video",
        "giu chan",
    ],
    "avg_watch_time": [
        "average watch time",
        "avg watch time",
        "average view duration",
        "thoi gian xem trung binh",
    ],
}


def _normalize_text(text: str) -> str:
    """Lowercase, strip accents, and collapse whitespace for header/filename matching."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    ascii_text = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    ascii_text = ascii_text.replace("đ", "d").replace("Đ", "D").lower()
    ascii_text = re.sub(r"[^a-z0-9]+", " ", ascii_text).strip()
    return ascii_text


def _parse_int(value: Any) -> int:
    if value is None:
        return 0
    s = str(value).strip().replace(",", "").replace(" ", "")
    if not s or s in {"-", "--", "N/A", "n/a", "null"}:
        return 0
    mult = 1.0
    lower = s.lower()
    if lower.endswith("k"):
        mult = 1_000.0
        s = s[:-1]
    elif lower.endswith("m"):
        mult = 1_000_000.0
        s = s[:-1]
    elif lower.endswith("b"):
        mult = 1_000_000_000.0
        s = s[:-1]
    try:
        return int(round(float(s) * mult))
    except ValueError:
        return 0


def _parse_percent(value: Any) -> float | None:
    if value is None:
        return None
    s = str(value).strip().replace(",", ".")
    if not s or s in {"-", "--", "N/A", "n/a", "null"}:
        return None
    is_pct = "%" in s
    s = s.replace("%", "").strip()
    try:
        num = float(s)
    except ValueError:
        return None
    # Convert 0..1 ratio to 0..100 percentage if no '%' sign and clearly a fraction
    if not is_pct and 0.0 < num <= 1.0:
        num *= 100.0
    return round(num, 2)


def _parse_duration_sec(value: Any) -> float | None:
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s or s in {"-", "--", "n/a", "null"}:
        return None
    # mm:ss or hh:mm:ss
    if ":" in s:
        parts = s.split(":")
        try:
            nums = [float(p) for p in parts]
            if len(nums) == 2:
                return round(nums[0] * 60 + nums[1], 1)
            if len(nums) == 3:
                return round(nums[0] * 3600 + nums[1] * 60 + nums[2], 1)
        except ValueError:
            return None
    s = s.replace("sec", "").replace("s", "").replace(",", ".").strip()
    try:
        return round(float(s), 1)
    except ValueError:
        return None


def _match_columns(headers: list[str]) -> dict[str, str]:
    """Map canonical metric names to actual CSV column names."""
    norm_headers = {h: _normalize_text(h) for h in headers if h is not None}
    mapping: dict[str, str] = {}

    for field, aliases in COLUMN_ALIASES.items():
        # Exact match pass first
        for orig, norm in norm_headers.items():
            if norm in aliases:
                mapping[field] = orig
                break
        if field in mapping:
            continue
        # Substring match pass
        for orig, norm in norm_headers.items():
            if any(alias in norm for alias in aliases):
                mapping[field] = orig
                break
    return mapping


def find_latest_tiktok_csv(channel: ChannelConfig) -> Path | None:
    """
    Find the most recently modified CSV for a channel.
    Checks:
      1. Channel's dedicated folder (e.g., inbox_stats/tiktok/tram_an/*.csv)
      2. Flat files in inbox_stats/tiktok/*.csv whose filename matches channel slug or aliases.
    """
    candidates: list[Path] = []

    if channel.tiktok_csv_dir.exists() and channel.tiktok_csv_dir.is_dir():
        candidates.extend(channel.tiktok_csv_dir.glob("*.csv"))

    if SHARED_TIKTOK_INBOX.exists() and SHARED_TIKTOK_INBOX.is_dir():
        norm_aliases = {_normalize_text(a) for a in channel.aliases + [channel.name, channel.slug]}
        norm_aliases.discard("")
        for csv_file in SHARED_TIKTOK_INBOX.glob("*.csv"):
            norm_stem = _normalize_text(csv_file.stem)
            if any(alias in norm_stem for alias in norm_aliases):
                candidates.append(csv_file)

    if not candidates:
        return None

    unique_candidates = list({p.resolve() for p in candidates})
    unique_candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return unique_candidates[0]


def parse_tiktok_csv_file(csv_path: Path) -> dict[str, Any]:
    """Parse a single TikTok Studio CSV file into normalized metrics and video list."""
    raw_text = csv_path.read_text(encoding="utf-8-sig", errors="replace")
    if not raw_text.strip():
        return {
            "status": "skipped",
            "platform": "tiktok",
            "reason": f"File CSV rỗng: {csv_path.name}",
        }

    # Detect delimiter safely (comma, semicolon, tab)
    sample = raw_text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ","

    reader = csv.DictReader(raw_text.splitlines(), delimiter=delimiter)
    if not reader.fieldnames:
        return {
            "status": "error",
            "platform": "tiktok",
            "reason": f"Không đọc được header CSV: {csv_path.name}",
        }

    col_map = _match_columns(list(reader.fieldnames))
    if "views" not in col_map:
        return {
            "status": "error",
            "platform": "tiktok",
            "reason": f"Không tìm thấy cột lượt xem (views) trong {csv_path.name}",
        }

    videos: list[dict[str, Any]] = []
    for idx, row in enumerate(reader, start=1):
        views = _parse_int(row.get(col_map["views"]))
        likes = _parse_int(row.get(col_map["likes"])) if "likes" in col_map else 0
        comments = _parse_int(row.get(col_map["comments"])) if "comments" in col_map else 0
        shares = _parse_int(row.get(col_map["shares"])) if "shares" in col_map else 0
        retention = _parse_percent(row.get(col_map["retention"])) if "retention" in col_map else None
        avg_watch = (
            _parse_duration_sec(row.get(col_map["avg_watch_time"]))
            if "avg_watch_time" in col_map
            else None
        )

        title = (
            str(row.get(col_map["title"]) or "").strip()
            if "title" in col_map
            else f"TikTok Video #{idx}"
        ) or f"TikTok Video #{idx}"

        raw_vid = str(row.get(col_map["video_id"]) or "").strip() if "video_id" in col_map else ""
        if not raw_vid:
            digest = hashlib.sha1(f"{title}:{idx}".encode("utf-8")).hexdigest()[:12]
            raw_vid = f"tt_{digest}"

        published_at = (
            str(row.get(col_map["published_at"]) or "").strip() or None
            if "published_at" in col_map
            else None
        )

        videos.append(
            {
                "video_id": raw_vid,
                "title": title,
                "published_at": published_at,
                "views": views,
                "likes": likes,
                "comments": comments,
                "shares": shares,
                "avg_retention_pct": retention,
                "avg_view_duration_sec": avg_watch,
            }
        )

    if not videos:
        return {
            "status": "skipped",
            "platform": "tiktok",
            "reason": f"CSV không có dòng dữ liệu nào: {csv_path.name}",
        }

    videos_sorted = sorted(videos, key=lambda x: x["views"], reverse=True)
    ret_values = [float(v["avg_retention_pct"]) for v in videos if v["avg_retention_pct"] is not None]
    avg_ret = round(sum(ret_values) / len(ret_values), 2) if ret_values else None

    videos_with_ret = [v for v in videos if v["avg_retention_pct"] is not None]
    worst_ret_video = (
        min(videos_with_ret, key=lambda x: float(x["avg_retention_pct"]))
        if videos_with_ret
        else None
    )
    top_video = videos_sorted[0]

    metrics = {
        "source_csv": csv_path.name,
        "views": sum(v["views"] for v in videos),
        "likes": sum(v["likes"] for v in videos),
        "comments": sum(v["comments"] for v in videos),
        "shares": sum(v["shares"] for v in videos),
        "subscribers": 0,
        "video_count": len(videos),
        "avg_retention_pct": avg_ret,
        "watch_time_minutes": None,
        "top_video_title": top_video["title"],
        "top_video_views": top_video["views"],
        "worst_retention_video_title": worst_ret_video["title"] if worst_ret_video else None,
        "worst_retention_pct": worst_ret_video["avg_retention_pct"] if worst_ret_video else None,
    }

    return {
        "status": "ok",
        "platform": "tiktok",
        "source_file": str(csv_path),
        "metrics": metrics,
        "videos": videos_sorted,
    }


def load_tiktok_last_updated(metadata_path: Path | None = None) -> dict[str, str]:
    """Load inbox_stats/tiktok/last_updated.json mapping channel_slug -> 'YYYY-MM-DD HH:MM'."""
    path = metadata_path or LAST_UPDATED_PATH
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v).strip() for k, v in data.items() if v}
    except Exception as exc:  # noqa: BLE001
        logger.warning("[TikTok] Không đọc được %s: %s", path, exc)
    return {}


def format_last_updated_display(raw_ts: str | None, fallback_file: Path | None = None) -> str | None:
    """Format 'YYYY-MM-DD HH:MM' into 'DD/MM/YYYY HH:MM' for Telegram display."""
    if raw_ts:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M"):
            try:
                return datetime.strptime(raw_ts.strip(), fmt).strftime("%d/%m/%Y %H:%M")
            except ValueError:
                continue
        return raw_ts.strip()

    if fallback_file and fallback_file.exists():
        return datetime.fromtimestamp(fallback_file.stat().st_mtime).strftime("%d/%m/%Y %H:%M")
    return None


def fetch_tiktok_channel_stats(
    channel: ChannelConfig,
    metadata_path: Path | None = None,
) -> dict[str, Any]:
    """Locate and parse the latest TikTok CSV for a channel, attaching last_updated metadata."""
    last_updated_map = load_tiktok_last_updated(metadata_path)
    raw_last_updated = last_updated_map.get(channel.slug)

    latest_csv = find_latest_tiktok_csv(channel)
    if latest_csv is None:
        logger.info("[TikTok] No CSV found for '%s' — skipping.", channel.name)
        return {
            "status": "skipped",
            "platform": "tiktok",
            "last_updated": raw_last_updated,
            "last_updated_display": format_last_updated_display(raw_last_updated),
            "reason": f"Chưa có file CSV trong {channel.tiktok_csv_dir.name}/ hoặc inbox_stats/tiktok/",
        }

    logger.info("[TikTok] Parsing latest CSV for '%s': %s", channel.name, latest_csv.name)
    try:
        result = parse_tiktok_csv_file(latest_csv)
        display_ts = format_last_updated_display(raw_last_updated, fallback_file=latest_csv)
        result["last_updated"] = raw_last_updated
        result["last_updated_display"] = display_ts
        if isinstance(result.get("metrics"), dict):
            result["metrics"]["last_updated"] = raw_last_updated
            result["metrics"]["last_updated_display"] = display_ts
        return result
    except Exception as exc:  # noqa: BLE001
        logger.exception("[TikTok] Failed parsing CSV %s", latest_csv)
        return {
            "status": "error",
            "platform": "tiktok",
            "last_updated": raw_last_updated,
            "last_updated_display": format_last_updated_display(raw_last_updated),
            "reason": str(exc),
        }
