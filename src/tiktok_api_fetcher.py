"""TikTok Display API v2 fetcher with automatic OAuth token refresh and graceful Sandbox scope fallback."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppSettings, ChannelConfig

logger = logging.getLogger(__name__)

TIKTOK_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
TIKTOK_USER_INFO_URL = "https://open.tiktokapis.com/v2/user/info/"
TIKTOK_VIDEO_LIST_URL = "https://open.tiktokapis.com/v2/video/list/"

USER_INFO_BASIC_FIELDS = "open_id,display_name"
USER_INFO_FIELDS = "open_id,display_name,username,follower_count,following_count,likes_count,video_count"
VIDEO_LIST_FIELDS = "id,title,video_description,create_time,duration,view_count,like_count,comment_count,share_count"


def _now_display(tz_name: str) -> str:
    try:
        dt = datetime.now(ZoneInfo(tz_name))
    except Exception:  # noqa: BLE001
        dt = datetime.now()
    return dt.strftime("%d/%m/%Y %H:%M")


def _extract_token_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle both flat token payloads and responses where fields are nested under `data`."""
    if not isinstance(payload, dict):
        return {}
    nested = payload.get("data")
    if isinstance(nested, dict) and ("access_token" in nested or "refresh_token" in nested):
        merged = {**payload, **nested}
        return merged
    return dict(payload)


def _format_api_error(resp: Any) -> str:
    """Extract structured TikTok error JSON (code/message/log_id) for clear diagnostics."""
    status_code = getattr(resp, "status_code", "?")
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        text = (getattr(resp, "text", "") or "").strip()[:400]
        return f"HTTP {status_code} | raw={text}"

    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            code = err.get("code")
            msg = err.get("message")
            log_id = err.get("log_id") or body.get("log_id")
            return f"HTTP {status_code} | code={code} | message={msg} | log_id={log_id}"
        code = body.get("error") or body.get("error_code")
        msg = body.get("error_description") or body.get("message")
        log_id = body.get("log_id")
        return f"HTTP {status_code} | code={code} | message={msg} | log_id={log_id} | body={json.dumps(body, ensure_ascii=False)}"

    return f"HTTP {status_code} | body={body}"


def _load_token_data(token_path: Path) -> dict[str, Any]:
    raw = json.loads(token_path.read_text(encoding="utf-8"))
    return _extract_token_fields(raw)


def _save_token_data(token_path: Path, data: dict[str, Any]) -> None:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def refresh_tiktok_token(
    token_path: Path,
    token_data: dict[str, Any],
    client_key: str,
    client_secret: str,
    timeout_sec: int = 20,
) -> dict[str, Any]:
    """Refresh an expired TikTok OAuth access_token, handling flat or nested `data` payloads."""
    import requests

    normalized_existing = _extract_token_fields(token_data)
    refresh_tok = str(normalized_existing.get("refresh_token", "")).strip()
    if not refresh_tok:
        raise RuntimeError(
            f"Token TikTok ({token_path.name}) đã hết hạn và không có refresh_token. "
            "Hãy chạy lại auth_tiktok.py."
        )
    if not client_key or not client_secret:
        raise RuntimeError(
            "Thiếu TIKTOK_CLIENT_KEY hoặc TIKTOK_CLIENT_SECRET trong .env để refresh token TikTok."
        )

    resp = requests.post(
        TIKTOK_TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": client_key,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_tok,
        },
        timeout=timeout_sec,
    )
    if not resp.ok:
        detail = _format_api_error(resp)
        logger.error("[TikTok API] Refresh token thất bại (%s): %s", token_path.name, detail)
        raise RuntimeError(f"TikTok token refresh thất bại: {detail}")

    raw_payload = resp.json()
    token_fields = _extract_token_fields(raw_payload)
    new_access_token = str(token_fields.get("access_token", "")).strip()
    if not new_access_token:
        logger.error("[TikTok API] Refresh response thiếu access_token: %s", raw_payload)
        raise RuntimeError(f"TikTok token refresh không trả về access_token: {raw_payload}")

    now = int(time.time())
    expires_in = int(token_fields.get("expires_in", 86400) or 86400)
    refresh_expires_in = int(token_fields.get("refresh_expires_in", 31536000) or 31536000)

    updated = {
        **normalized_existing,
        **token_fields,
        "access_token": new_access_token,
        "refresh_token": str(token_fields.get("refresh_token") or refresh_tok).strip(),
        "obtained_at": now,
        "expires_at": now + expires_in,
        "refresh_expires_at": now + refresh_expires_in,
    }
    _save_token_data(token_path, updated)
    logger.info("[TikTok API] Đã refresh token thành công: %s", token_path.name)
    return updated


def normalize_tiktok_api_response(
    channel: ChannelConfig,
    user_info: dict[str, Any],
    raw_videos: list[dict[str, Any]],
    tz_name: str = "Asia/Ho_Chi_Minh",
    scope_note: str | None = None,
) -> dict[str, Any]:
    """Normalize TikTok Display API v2 user + video payloads into the reporter schema."""
    videos: list[dict[str, Any]] = []
    for idx, v in enumerate(raw_videos, start=1):
        vid = str(v.get("id") or f"tt_api_{idx}")
        title = (str(v.get("title") or v.get("video_description") or "").strip()) or f"TikTok Video #{idx}"
        create_ts = v.get("create_time")
        published_at = (
            datetime.fromtimestamp(int(create_ts), tz=timezone.utc).isoformat()
            if create_ts
            else None
        )
        videos.append(
            {
                "video_id": vid,
                "title": title[:300],
                "published_at": published_at,
                "views": int(v.get("view_count", 0) or 0),
                "likes": int(v.get("like_count", 0) or 0),
                "comments": int(v.get("comment_count", 0) or 0),
                "shares": int(v.get("share_count", 0) or 0),
                "avg_retention_pct": None,  # Display API v2 does not expose retention %
                "avg_view_duration_sec": None,
                "duration_sec": int(v.get("duration", 0) or 0),
            }
        )

    videos_sorted = sorted(videos, key=lambda x: x["views"], reverse=True)
    top_video = videos_sorted[0] if videos_sorted else None
    updated_disp = _now_display(tz_name)

    total_recent_views = sum(v["views"] for v in videos_sorted)
    total_recent_comments = sum(v["comments"] for v in videos_sorted)
    total_recent_shares = sum(v["shares"] for v in videos_sorted)
    profile_likes = int(user_info.get("likes_count", 0) or 0)
    total_likes = profile_likes if profile_likes > 0 else sum(v["likes"] for v in videos_sorted)

    metrics: dict[str, Any] = {
        "data_source": "tiktok_display_api_v2",
        "account_name": user_info.get("display_name") or user_info.get("username") or channel.name,
        "username": user_info.get("username"),
        "views": total_recent_views,
        "likes": total_likes,
        "comments": total_recent_comments,
        "shares": total_recent_shares,
        "subscribers": int(user_info.get("follower_count", 0) or 0),
        "video_count": int(user_info.get("video_count", len(videos_sorted)) or len(videos_sorted)),
        "avg_retention_pct": None,
        "watch_time_minutes": None,
        "top_video_title": top_video["title"] if top_video else None,
        "top_video_views": top_video["views"] if top_video else None,
        "worst_retention_video_title": None,
        "worst_retention_pct": None,
        "last_updated_display": updated_disp,
    }
    if scope_note:
        metrics["scope_note"] = scope_note

    return {
        "status": "ok",
        "platform": "tiktok",
        "source": "tiktok_display_api_v2",
        "last_updated_display": updated_disp,
        "metrics": metrics,
        "videos": videos_sorted,
    }


def _call_user_info(access_token: str, fields: str, timeout_sec: int) -> Any:
    import requests

    return requests.get(
        TIKTOK_USER_INFO_URL,
        params={"fields": fields},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=timeout_sec,
    )


def fetch_tiktok_api_stats(
    channel: ChannelConfig,
    settings: AppSettings,
    max_videos: int = 20,
    timeout_sec: int = 20,
) -> dict[str, Any]:
    """
    Fetch TikTok user stats & recent video stats via official TikTok Display API v2.
    - Logs full JSON error (code/message/log_id) on 401/errors instead of blind raise_for_status().
    - Refreshes expired token and updates in-memory access_token cleanly (handles nested `data`).
    - Falls back gracefully to `fields=open_id,display_name` (user.info.basic) if stats/video scopes
      are not yet granted in Sandbox, reporting clearly that auth is valid but stats are unavailable.
    """
    token_path = channel.tiktok_token_path
    if not token_path.exists():
        logger.info(
            "[TikTok API] Skipping '%s' — token not found at %s",
            channel.name,
            token_path,
        )
        return {
            "status": "skipped",
            "platform": "tiktok",
            "reason": f"Chưa có token TikTok API ({token_path.name})",
        }

    try:
        import requests

        token_data = _load_token_data(token_path)
        refreshed_this_run = False
        expires_at = int(token_data.get("expires_at", 0) or 0)
        if not token_data.get("access_token") or (expires_at and time.time() >= expires_at - 300):
            token_data = refresh_tiktok_token(
                token_path=token_path,
                token_data=token_data,
                client_key=settings.tiktok_client_key,
                client_secret=settings.tiktok_client_secret,
                timeout_sec=timeout_sec,
            )
            refreshed_this_run = True

        access_token = str(token_data["access_token"]).strip()

        # 1. Fetch full user info & stats
        u_resp = _call_user_info(access_token, USER_INFO_FIELDS, timeout_sec)
        if u_resp.status_code == 401:
            first_err = _format_api_error(u_resp)
            logger.warning(
                "[TikTok API] v2/user/info/ trả 401 cho '%s': %s",
                channel.name,
                first_err,
            )
            if not refreshed_this_run:
                logger.info("[TikTok API] Thử refresh token cho '%s' và gọi lại v2/user/info/...", channel.name)
                token_data = refresh_tiktok_token(
                    token_path=token_path,
                    token_data=token_data,
                    client_key=settings.tiktok_client_key,
                    client_secret=settings.tiktok_client_secret,
                    timeout_sec=timeout_sec,
                )
                refreshed_this_run = True
                # Explicitly update access_token in memory from refreshed payload
                access_token = str(token_data["access_token"]).strip()
                u_resp = _call_user_info(access_token, USER_INFO_FIELDS, timeout_sec)

        # If full user.info.stats failed (401/403 or scope error), probe user.info.basic to verify auth
        u_json: dict[str, Any] = {}
        full_user_ok = False
        if u_resp.ok:
            u_json = u_resp.json()
            u_err = u_json.get("error", {})
            full_user_ok = u_err.get("code") in {None, "ok"}

        if not full_user_ok:
            full_err_detail = _format_api_error(u_resp)
            logger.warning(
                "[TikTok API] Không lấy được full user.info.stats cho '%s' (%s). "
                "Thử fallback sang user.info.basic (fields=%s)...",
                channel.name,
                full_err_detail,
                USER_INFO_BASIC_FIELDS,
            )
            basic_resp = _call_user_info(access_token, USER_INFO_BASIC_FIELDS, timeout_sec)
            if basic_resp.ok:
                basic_json = basic_resp.json()
                basic_err = basic_json.get("error", {})
                if basic_err.get("code") in {None, "ok"}:
                    basic_user = basic_json.get("data", {}).get("user", {})
                    disp_name = basic_user.get("display_name") or channel.name
                    open_id = basic_user.get("open_id") or ""
                    logger.info(
                        "[TikTok API] Auth CÒN SỐNG cho '%s' (display_name='%s', open_id='%s'), "
                        "nhưng chưa có scope user.info.stats / video.list trong Sandbox.",
                        channel.name,
                        disp_name,
                        open_id,
                    )
                    return {
                        "status": "skipped",
                        "platform": "tiktok",
                        "auth_ok": True,
                        "account_name": disp_name,
                        "open_id": open_id,
                        "reason": (
                            f"Auth TikTok OK ({disp_name}) nhưng chưa có stats "
                            "(thiếu scope user.info.stats / video.list trong Sandbox)"
                        ),
                    }

            basic_err_detail = _format_api_error(basic_resp)
            logger.error(
                "[TikTok API] Fallback user.info.basic cũng thất bại cho '%s': %s",
                channel.name,
                basic_err_detail,
            )
            return {
                "status": "error",
                "platform": "tiktok",
                "reason": f"TikTok v2/user/info/ lỗi: {full_err_detail}",
            }

        user_info = u_json.get("data", {}).get("user", {})

        # 2. Fetch recent video list (graceful fallback if video.list scope not granted)
        raw_videos: list[dict[str, Any]] = []
        scope_note: str | None = None
        v_resp = requests.post(
            TIKTOK_VIDEO_LIST_URL,
            params={"fields": VIDEO_LIST_FIELDS},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json={"max_count": min(max(max_videos, 1), 20)},
            timeout=timeout_sec,
        )
        if not v_resp.ok:
            v_detail = _format_api_error(v_resp)
            logger.warning(
                "[TikTok API] v2/video/list/ thất bại cho '%s' (%s) — tiếp tục với stats kênh (chưa có danh sách video).",
                channel.name,
                v_detail,
            )
            scope_note = "Chưa lấy được danh sách video (thiếu scope video.list hoặc lỗi API)"
        else:
            v_json = v_resp.json()
            v_err = v_json.get("error", {})
            if v_err.get("code") not in {None, "ok"}:
                logger.warning(
                    "[TikTok API] v2/video/list/ trả lỗi cho '%s': %s — tiếp tục với stats kênh.",
                    channel.name,
                    v_err,
                )
                scope_note = f"Chưa lấy được danh sách video ({v_err.get('code')})"
            else:
                raw_videos = v_json.get("data", {}).get("videos", [])

        return normalize_tiktok_api_response(
            channel=channel,
            user_info=user_info,
            raw_videos=raw_videos,
            tz_name=settings.timezone,
            scope_note=scope_note,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("[TikTok API] Failed fetching channel '%s'", channel.name)
        return {
            "status": "error",
            "platform": "tiktok",
            "reason": str(exc),
        }
