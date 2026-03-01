from __future__ import annotations

import csv
import io
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class YouTubeHistoryStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    input_url TEXT NOT NULL,
                    resolved_url TEXT,
                    video_id TEXT,
                    title TEXT,
                    description TEXT,
                    published_time_iso_utc TEXT,
                    channel_id TEXT,
                    channel_name TEXT,
                    channel_url TEXT,
                    views INTEGER,
                    likes INTEGER,
                    comments INTEGER,
                    shares INTEGER,
                    favorites INTEGER,
                    video_cover TEXT,
                    video_duration_seconds INTEGER,
                    source_script TEXT,
                    fetch_method TEXT,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    error_code TEXT,
                    error_message TEXT,
                    extracted_at_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_yt_snapshots_created_at
                ON snapshots(extracted_at_utc DESC);

                CREATE INDEX IF NOT EXISTS idx_yt_snapshots_video_id
                ON snapshots(video_id);
                """
            )

    def save_success(self, request_id: str, input_url: str, data: dict[str, Any], cache_hit: bool) -> None:
        stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
        author = data.get("author") if isinstance(data.get("author"), dict) else {}
        video = data.get("video") if isinstance(data.get("video"), dict) else {}

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO snapshots (
                    request_id, status, input_url, resolved_url, video_id, title, description, published_time_iso_utc,
                    channel_id, channel_name, channel_url, views, likes, comments, shares, favorites,
                    video_cover, video_duration_seconds, source_script, fetch_method, cache_hit, error_code, error_message, extracted_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    "success",
                    input_url,
                    data.get("resolved_url"),
                    data.get("video_id"),
                    data.get("title"),
                    data.get("description"),
                    data.get("published_time_iso_utc"),
                    author.get("id"),
                    author.get("name"),
                    author.get("channel_url"),
                    stats.get("views"),
                    stats.get("likes"),
                    stats.get("comments"),
                    stats.get("shares"),
                    stats.get("favorites"),
                    video.get("cover"),
                    video.get("duration_seconds"),
                    data.get("source_script"),
                    data.get("fetch_method"),
                    1 if cache_hit else 0,
                    None,
                    None,
                    str(data.get("extracted_at_utc") or _utc_now_iso()),
                ),
            )

    def save_error(self, request_id: str, input_url: str, error_code: str, error_message: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO snapshots (
                    request_id, status, input_url, cache_hit, error_code, error_message, extracted_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    "error",
                    input_url,
                    0,
                    error_code,
                    error_message,
                    _utc_now_iso(),
                ),
            )

    def get_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 500))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM snapshots
                ORDER BY id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def export_recent_csv(self, limit: int = 200) -> str:
        records = self.get_recent(limit=limit)
        output = io.StringIO()
        writer = csv.DictWriter(
            output,
            fieldnames=[
                "id",
                "request_id",
                "status",
                "input_url",
                "resolved_url",
                "video_id",
                "title",
                "description",
                "published_time_iso_utc",
                "channel_id",
                "channel_name",
                "channel_url",
                "views",
                "likes",
                "comments",
                "shares",
                "favorites",
                "video_cover",
                "video_duration_seconds",
                "source_script",
                "fetch_method",
                "cache_hit",
                "error_code",
                "error_message",
                "extracted_at_utc",
            ],
        )
        writer.writeheader()
        writer.writerows(records)
        return output.getvalue()
