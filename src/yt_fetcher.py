"""YouTube Data API v3 + YouTube Analytics API v2 fetcher with auto token refresh."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .config import ChannelConfig

logger = logging.getLogger(__name__)

YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]


def _load_and_refresh_credentials(token_path: Path):
    """Load OAuth credentials from disk and refresh automatically if expired."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = Credentials.from_authorized_user_file(str(token_path), scopes=YOUTUBE_SCOPES)
    if creds.expired:
        if creds.refresh_token:
            logger.info("Refreshing expired YouTube OAuth token: %s", token_path.name)
            creds.refresh(Request())
            token_path.write_text(creds.to_json(), encoding="utf-8")
        else:
            raise RuntimeError(
                f"Token expired and has no refresh_token ({token_path.name}). Re-run auth_youtube.py."
            )
    return creds


def fetch_youtube_channel_stats(
    channel: ChannelConfig,
    recent_video_limit: int = 12,
    analytics_days: int = 7,
) -> dict[str, Any]:
    """
    Fetch channel stats, recent videos, and analytics retention metrics from YouTube.
    Gracefully skips if the channel does not yet have an OAuth token.
    """
    if not channel.youtube_token_path.exists():
        logger.warning(
            "[YouTube] Skipping '%s' — token not found at %s",
            channel.name,
            channel.youtube_token_path,
        )
        return {
            "status": "skipped",
            "platform": "youtube",
            "reason": f"Chưa có token OAuth ({channel.youtube_token_path.name})",
        }

    try:
        from googleapiclient.discovery import build
        from googleapiclient.errors import HttpError
    except ImportError as exc:
        return {
            "status": "error",
            "platform": "youtube",
            "reason": f"Thiếu thư viện Google API ({exc}). Chạy: pip install -r requirements.txt",
        }

    try:
        creds = _load_and_refresh_credentials(channel.youtube_token_path)
        yt_data = build("youtube", "v3", credentials=creds, cache_discovery=False)
        yt_analytics = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)

        # 1. Channel overview
        ch_resp = yt_data.channels().list(
            part="snippet,statistics,contentDetails",
            mine=True,
        ).execute()
        items = ch_resp.get("items", [])
        if not items:
            return {
                "status": "error",
                "platform": "youtube",
                "reason": "Không tìm thấy kênh YouTube gắn với token này.",
            }

        ch_item = items[0]
        ch_stats = ch_item.get("statistics", {})
        uploads_playlist = (
            ch_item.get("contentDetails", {})
            .get("relatedPlaylists", {})
            .get("uploads")
        )

        # 2. Recent uploaded videos
        video_ids: list[str] = []
        if uploads_playlist:
            pl_resp = yt_data.playlistItems().list(
                part="contentDetails",
                playlistId=uploads_playlist,
                maxResults=min(max(recent_video_limit, 1), 50),
            ).execute()
            video_ids = [
                it["contentDetails"]["videoId"]
                for it in pl_resp.get("items", [])
                if it.get("contentDetails", {}).get("videoId")
            ]

        videos_by_id: dict[str, dict[str, Any]] = {}
        if video_ids:
            vid_resp = yt_data.videos().list(
                part="snippet,statistics",
                id=",".join(video_ids),
            ).execute()
            for v in vid_resp.get("items", []):
                vid = v["id"]
                st = v.get("statistics", {})
                sn = v.get("snippet", {})
                videos_by_id[vid] = {
                    "video_id": vid,
                    "title": sn.get("title", "Untitled"),
                    "published_at": sn.get("publishedAt"),
                    "views": int(st.get("viewCount", 0) or 0),
                    "likes": int(st.get("likeCount", 0) or 0),
                    "comments": int(st.get("commentCount", 0) or 0),
                    "shares": 0,
                    "avg_retention_pct": None,
                    "avg_view_duration_sec": None,
                }

        # 3. YouTube Analytics API (channel-level + per-video retention over last N days)
        end_date = date.today().isoformat()
        start_date = (date.today() - timedelta(days=analytics_days)).isoformat()

        analytics_summary: dict[str, Any] = {
            "window_days": analytics_days,
            "views_window": 0,
            "watch_time_minutes": 0.0,
            "avg_view_duration_sec": None,
            "avg_retention_pct": None,
            "subscribers_gained": 0,
            "subscribers_lost": 0,
        }

        try:
            an_resp = yt_analytics.reports().query(
                ids="channel==MINE",
                startDate=start_date,
                endDate=end_date,
                metrics=(
                    "views,estimatedMinutesWatched,averageViewDuration,"
                    "averageViewPercentage,subscribersGained,subscribersLost"
                ),
            ).execute()
            rows = an_resp.get("rows", [])
            if rows:
                row = rows[0]
                analytics_summary["views_window"] = int(row[0] or 0)
                analytics_summary["watch_time_minutes"] = round(float(row[1] or 0.0), 2)
                analytics_summary["avg_view_duration_sec"] = round(float(row[2] or 0.0), 1)
                analytics_summary["avg_retention_pct"] = round(float(row[3] or 0.0), 2)
                analytics_summary["subscribers_gained"] = int(row[4] or 0)
                analytics_summary["subscribers_lost"] = int(row[5] or 0)
        except HttpError as exc:
            logger.warning("[YouTube Analytics] Channel query failed for %s: %s", channel.slug, exc)

        if video_ids:
            try:
                vid_an_resp = yt_analytics.reports().query(
                    ids="channel==MINE",
                    startDate=start_date,
                    endDate=end_date,
                    dimensions="video",
                    metrics="views,averageViewDuration,averageViewPercentage,shares",
                    filters=f"video=={','.join(video_ids[:50])}",
                    sort="-views",
                    maxResults=50,
                ).execute()
                for row in vid_an_resp.get("rows", []):
                    vid = str(row[0])
                    if vid in videos_by_id:
                        videos_by_id[vid]["avg_view_duration_sec"] = round(float(row[2] or 0.0), 1)
                        videos_by_id[vid]["avg_retention_pct"] = round(float(row[3] or 0.0), 2)
                        videos_by_id[vid]["shares"] = int(row[4] or 0)
            except HttpError as exc:
                logger.warning("[YouTube Analytics] Video query failed for %s: %s", channel.slug, exc)

        videos = list(videos_by_id.values())
        videos_sorted_views = sorted(videos, key=lambda x: x["views"], reverse=True)
        videos_with_ret = [v for v in videos if v.get("avg_retention_pct") is not None and v["views"] >= 10]
        if not videos_with_ret:
            videos_with_ret = [v for v in videos if v.get("avg_retention_pct") is not None]
        worst_ret_video = (
            min(videos_with_ret, key=lambda x: float(x["avg_retention_pct"]))
            if videos_with_ret
            else None
        )
        top_video = videos_sorted_views[0] if videos_sorted_views else None

        total_likes_recent = sum(v["likes"] for v in videos)
        total_comments_recent = sum(v["comments"] for v in videos)
        total_shares_recent = sum(v["shares"] for v in videos)
        recent_videos_views = sum(v["views"] for v in videos)
        channel_views_raw = int(ch_stats.get("viewCount", 0) or 0)
        # YouTube Data API channels.statistics.viewCount often lags behind individual video views
        # (can stay 0 on new/Shorts channels even when videos already have views).
        effective_total_views = max(channel_views_raw, recent_videos_views)

        metrics = {
            "channel_title": ch_item.get("snippet", {}).get("title", channel.name),
            "channel_id": ch_item.get("id"),
            "views": effective_total_views,
            "channel_views_total": channel_views_raw,
            "recent_videos_views": recent_videos_views,
            "views_estimated_from_videos": channel_views_raw < recent_videos_views,
            "subscribers": int(ch_stats.get("subscriberCount", 0) or 0),
            "video_count": int(ch_stats.get("videoCount", 0) or 0),
            "likes": total_likes_recent,
            "comments": total_comments_recent,
            "shares": total_shares_recent,
            "avg_retention_pct": analytics_summary["avg_retention_pct"],
            "watch_time_minutes": analytics_summary["watch_time_minutes"],
            "views_7d_analytics": analytics_summary["views_window"],
            "subscribers_net_7d": (
                analytics_summary["subscribers_gained"] - analytics_summary["subscribers_lost"]
            ),
            "top_video_title": top_video["title"] if top_video else None,
            "top_video_views": top_video["views"] if top_video else None,
            "worst_retention_video_title": worst_ret_video["title"] if worst_ret_video else None,
            "worst_retention_pct": worst_ret_video["avg_retention_pct"] if worst_ret_video else None,
        }

        return {
            "status": "ok",
            "platform": "youtube",
            "metrics": metrics,
            "videos": videos_sorted_views,
        }

    except Exception as exc:  # noqa: BLE001
        logger.exception("[YouTube] Failed fetching channel '%s'", channel.name)
        return {
            "status": "error",
            "platform": "youtube",
            "reason": str(exc),
        }
