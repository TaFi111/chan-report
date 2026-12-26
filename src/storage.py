"""SQLite history storage for daily channel snapshots and 24h / 7d growth tracking."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date TEXT NOT NULL,
    channel_slug TEXT NOT NULL,
    platform TEXT NOT NULL,
    views INTEGER NOT NULL DEFAULT 0,
    likes INTEGER NOT NULL DEFAULT 0,
    comments INTEGER NOT NULL DEFAULT 0,
    shares INTEGER NOT NULL DEFAULT 0,
    subscribers INTEGER NOT NULL DEFAULT 0,
    avg_retention_pct REAL,
    watch_time_minutes REAL,
    video_count INTEGER NOT NULL DEFAULT 0,
    top_video_title TEXT,
    top_video_views INTEGER,
    worst_retention_video_title TEXT,
    worst_retention_pct REAL,
    raw_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(snapshot_date, channel_slug, platform)
);

CREATE TABLE IF NOT EXISTS video_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date TEXT NOT NULL,
    channel_slug TEXT NOT NULL,
    platform TEXT NOT NULL,
    video_id TEXT NOT NULL,
    title TEXT NOT NULL,
    published_at TEXT,
    views INTEGER NOT NULL DEFAULT 0,
    likes INTEGER NOT NULL DEFAULT 0,
    comments INTEGER NOT NULL DEFAULT 0,
    shares INTEGER NOT NULL DEFAULT 0,
    avg_retention_pct REAL,
    avg_view_duration_sec REAL,
    created_at TEXT NOT NULL,
    UNIQUE(snapshot_date, channel_slug, platform, video_id)
);

CREATE INDEX IF NOT EXISTS idx_daily_lookup
    ON daily_snapshots(channel_slug, platform, snapshot_date);

CREATE INDEX IF NOT EXISTS idx_video_lookup
    ON video_snapshots(channel_slug, platform, snapshot_date);
"""


class HistoryStore:
    """Manages SQLite persistence for daily channel and video snapshots."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def save_snapshot(
        self,
        snapshot_date: str,
        channel_slug: str,
        platform: str,
        metrics: dict[str, Any],
        videos: list[dict[str, Any]] | None = None,
    ) -> None:
        """Upsert a daily snapshot for a channel/platform and its video records."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_snapshots (
                    snapshot_date, channel_slug, platform,
                    views, likes, comments, shares, subscribers,
                    avg_retention_pct, watch_time_minutes, video_count,
                    top_video_title, top_video_views,
                    worst_retention_video_title, worst_retention_pct,
                    raw_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(snapshot_date, channel_slug, platform) DO UPDATE SET
                    views = excluded.views,
                    likes = excluded.likes,
                    comments = excluded.comments,
                    shares = excluded.shares,
                    subscribers = excluded.subscribers,
                    avg_retention_pct = excluded.avg_retention_pct,
                    watch_time_minutes = excluded.watch_time_minutes,
                    video_count = excluded.video_count,
                    top_video_title = excluded.top_video_title,
                    top_video_views = excluded.top_video_views,
                    worst_retention_video_title = excluded.worst_retention_video_title,
                    worst_retention_pct = excluded.worst_retention_pct,
                    raw_json = excluded.raw_json,
                    created_at = excluded.created_at
                """,
                (
                    snapshot_date,
                    channel_slug,
                    platform,
                    int(metrics.get("views", 0) or 0),
                    int(metrics.get("likes", 0) or 0),
                    int(metrics.get("comments", 0) or 0),
                    int(metrics.get("shares", 0) or 0),
                    int(metrics.get("subscribers", 0) or 0),
                    metrics.get("avg_retention_pct"),
                    metrics.get("watch_time_minutes"),
                    int(metrics.get("video_count", 0) or 0),
                    metrics.get("top_video_title"),
                    metrics.get("top_video_views"),
                    metrics.get("worst_retention_video_title"),
                    metrics.get("worst_retention_pct"),
                    json.dumps(metrics, ensure_ascii=False, default=str),
                    now_iso,
                ),
            )

            for video in videos or []:
                vid = str(video.get("video_id") or video.get("title") or "unknown")[:180]
                conn.execute(
                    """
                    INSERT INTO video_snapshots (
                        snapshot_date, channel_slug, platform, video_id,
                        title, published_at, views, likes, comments, shares,
                        avg_retention_pct, avg_view_duration_sec, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(snapshot_date, channel_slug, platform, video_id) DO UPDATE SET
                        title = excluded.title,
                        published_at = excluded.published_at,
                        views = excluded.views,
                        likes = excluded.likes,
                        comments = excluded.comments,
                        shares = excluded.shares,
                        avg_retention_pct = excluded.avg_retention_pct,
                        avg_view_duration_sec = excluded.avg_view_duration_sec,
                        created_at = excluded.created_at
                    """,
                    (
                        snapshot_date,
                        channel_slug,
                        platform,
                        vid,
                        str(video.get("title", "Untitled"))[:300],
                        video.get("published_at"),
                        int(video.get("views", 0) or 0),
                        int(video.get("likes", 0) or 0),
                        int(video.get("comments", 0) or 0),
                        int(video.get("shares", 0) or 0),
                        video.get("avg_retention_pct"),
                        video.get("avg_view_duration_sec"),
                        now_iso,
                    ),
                )

    def _find_nearest_snapshot(
        self,
        channel_slug: str,
        platform: str,
        target_date: date,
        tolerance_days: int = 1,
    ) -> sqlite3.Row | None:
        start_d = (target_date - timedelta(days=tolerance_days)).isoformat()
        end_d = (target_date + timedelta(days=tolerance_days)).isoformat()
        target_iso = target_date.isoformat()

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM daily_snapshots
                WHERE channel_slug = ?
                  AND platform = ?
                  AND snapshot_date BETWEEN ? AND ?
                ORDER BY ABS(julianday(snapshot_date) - julianday(?)) ASC
                LIMIT 1
                """,
                (channel_slug, platform, start_d, end_d, target_iso),
            ).fetchall()
            return rows[0] if rows else None

    @staticmethod
    def _calc_delta(current: dict[str, Any], previous: sqlite3.Row | None) -> dict[str, Any] | None:
        if previous is None:
            return None

        cur_views = int(current.get("views", 0) or 0)
        prev_views = int(previous["views"] or 0)
        views_diff = cur_views - prev_views
        views_pct = round((views_diff / prev_views) * 100.0, 2) if prev_views > 0 else None

        cur_subs = int(current.get("subscribers", 0) or 0)
        prev_subs = int(previous["subscribers"] or 0)
        subs_diff = cur_subs - prev_subs

        cur_ret = current.get("avg_retention_pct")
        prev_ret = previous["avg_retention_pct"]
        ret_diff = (
            round(float(cur_ret) - float(prev_ret), 2)
            if cur_ret is not None and prev_ret is not None
            else None
        )

        return {
            "baseline_date": previous["snapshot_date"],
            "views_diff": views_diff,
            "views_pct": views_pct,
            "subscribers_diff": subs_diff,
            "retention_diff_pp": ret_diff,
        }

    def get_growth_comparison(
        self,
        channel_slug: str,
        platform: str,
        current_metrics: dict[str, Any],
        reference_date: str,
    ) -> dict[str, Any]:
        """Compute 24h and 7d growth deltas against stored historical snapshots."""
        ref = date.fromisoformat(reference_date)
        prev_24h = self._find_nearest_snapshot(channel_slug, platform, ref - timedelta(days=1), tolerance_days=0)
        if prev_24h is None:
            # Fallback to 2 days ago if yesterday's run was missed
            prev_24h = self._find_nearest_snapshot(channel_slug, platform, ref - timedelta(days=2), tolerance_days=0)

        prev_7d = self._find_nearest_snapshot(channel_slug, platform, ref - timedelta(days=7), tolerance_days=1)

        return {
            "delta_24h": self._calc_delta(current_metrics, prev_24h),
            "delta_7d": self._calc_delta(current_metrics, prev_7d),
        }
