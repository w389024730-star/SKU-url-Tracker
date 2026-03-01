from __future__ import annotations

import csv
import io
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class HistoryStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _column_exists(self, conn: sqlite3.Connection, table: str, column: str) -> bool:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(str(row["name"]) == column for row in rows)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS posts (
                    video_id TEXT PRIMARY KEY,
                    canonical_url TEXT,
                    resolved_url TEXT,
                    author_unique_id TEXT,
                    author_nickname TEXT,
                    description TEXT,
                    create_time_iso_utc TEXT,
                    first_seen_utc TEXT NOT NULL,
                    last_seen_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    region_hint TEXT,
                    input_url TEXT NOT NULL,
                    resolved_url TEXT,
                    video_id TEXT,
                    author_unique_id TEXT,
                    author_nickname TEXT,
                    description TEXT,
                    likes INTEGER,
                    comments INTEGER,
                    views INTEGER,
                    shares INTEGER,
                    favorites INTEGER,
                    video_cover TEXT,
                    video_dynamic_cover TEXT,
                    video_duration_seconds INTEGER,
                    video_width INTEGER,
                    video_height INTEGER,
                    video_ratio TEXT,
                    create_time_iso_utc TEXT,
                    extracted_at_utc TEXT NOT NULL,
                    source_script TEXT,
                    fetch_method TEXT,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    error_code TEXT,
                    error_message TEXT
                );

                CREATE TABLE IF NOT EXISTS track_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url TEXT NOT NULL,
                    region_hint TEXT NOT NULL,
                    interval_hours REAL NOT NULL,
                    duration_days REAL NOT NULL,
                    status TEXT NOT NULL,
                    start_at_utc TEXT NOT NULL,
                    end_at_utc TEXT NOT NULL,
                    next_run_at_utc TEXT NOT NULL,
                    last_run_at_utc TEXT,
                    total_runs INTEGER NOT NULL DEFAULT 0,
                    success_runs INTEGER NOT NULL DEFAULT 0,
                    failed_runs INTEGER NOT NULL DEFAULT 0,
                    last_error_code TEXT,
                    last_error_message TEXT,
                    created_at_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_snapshots_created_at
                ON snapshots(extracted_at_utc DESC);

                CREATE INDEX IF NOT EXISTS idx_snapshots_video_id
                ON snapshots(video_id);

                CREATE INDEX IF NOT EXISTS idx_snapshots_status
                ON snapshots(status);

                CREATE INDEX IF NOT EXISTS idx_track_jobs_status_next_run
                ON track_jobs(status, next_run_at_utc);
                """
            )

            # Backward-compatible migration for existing DBs.
            if not self._column_exists(conn, "snapshots", "track_id"):
                conn.execute("ALTER TABLE snapshots ADD COLUMN track_id INTEGER")
            if not self._column_exists(conn, "snapshots", "run_source"):
                conn.execute("ALTER TABLE snapshots ADD COLUMN run_source TEXT")
            if not self._column_exists(conn, "snapshots", "video_cover"):
                conn.execute("ALTER TABLE snapshots ADD COLUMN video_cover TEXT")
            if not self._column_exists(conn, "snapshots", "video_dynamic_cover"):
                conn.execute("ALTER TABLE snapshots ADD COLUMN video_dynamic_cover TEXT")
            if not self._column_exists(conn, "snapshots", "video_duration_seconds"):
                conn.execute("ALTER TABLE snapshots ADD COLUMN video_duration_seconds INTEGER")
            if not self._column_exists(conn, "snapshots", "video_width"):
                conn.execute("ALTER TABLE snapshots ADD COLUMN video_width INTEGER")
            if not self._column_exists(conn, "snapshots", "video_height"):
                conn.execute("ALTER TABLE snapshots ADD COLUMN video_height INTEGER")
            if not self._column_exists(conn, "snapshots", "video_ratio"):
                conn.execute("ALTER TABLE snapshots ADD COLUMN video_ratio TEXT")

            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_snapshots_track_id
                ON snapshots(track_id)
                """
            )

    def save_success(
        self,
        request_id: str,
        input_url: str,
        data: dict[str, Any],
        cache_hit: bool,
        track_id: int | None = None,
        run_source: str = "manual",
    ) -> None:
        stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
        author = data.get("author") if isinstance(data.get("author"), dict) else {}
        video = data.get("video") if isinstance(data.get("video"), dict) else {}
        extracted_at = _utc_now_iso() if cache_hit else str(data.get("extracted_at_utc") or _utc_now_iso())
        video_id = data.get("video_id")
        now = _utc_now_iso()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO snapshots (
                    request_id, status, region_hint, input_url, resolved_url, video_id,
                    author_unique_id, author_nickname, description, likes, comments, views, shares, favorites,
                    video_cover, video_dynamic_cover, video_duration_seconds, video_width, video_height, video_ratio,
                    create_time_iso_utc, extracted_at_utc, source_script, fetch_method, cache_hit,
                    error_code, error_message, track_id, run_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    "success",
                    data.get("region_hint"),
                    input_url,
                    data.get("resolved_url"),
                    video_id,
                    author.get("unique_id"),
                    author.get("nickname"),
                    data.get("description"),
                    stats.get("likes"),
                    stats.get("comments"),
                    stats.get("views"),
                    stats.get("shares"),
                    stats.get("favorites"),
                    video.get("cover"),
                    video.get("dynamic_cover"),
                    video.get("duration_seconds"),
                    video.get("width"),
                    video.get("height"),
                    video.get("ratio"),
                    data.get("create_time_iso_utc"),
                    extracted_at,
                    data.get("source_script"),
                    data.get("fetch_method"),
                    1 if cache_hit else 0,
                    None,
                    None,
                    track_id,
                    run_source,
                ),
            )

            if video_id:
                conn.execute(
                    """
                    INSERT INTO posts (
                        video_id, canonical_url, resolved_url, author_unique_id, author_nickname,
                        description, create_time_iso_utc, first_seen_utc, last_seen_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(video_id) DO UPDATE SET
                        canonical_url=excluded.canonical_url,
                        resolved_url=excluded.resolved_url,
                        author_unique_id=COALESCE(excluded.author_unique_id, posts.author_unique_id),
                        author_nickname=COALESCE(excluded.author_nickname, posts.author_nickname),
                        description=COALESCE(excluded.description, posts.description),
                        create_time_iso_utc=COALESCE(excluded.create_time_iso_utc, posts.create_time_iso_utc),
                        last_seen_utc=excluded.last_seen_utc
                    """,
                    (
                        video_id,
                        input_url,
                        data.get("resolved_url"),
                        author.get("unique_id"),
                        author.get("nickname"),
                        data.get("description"),
                        data.get("create_time_iso_utc"),
                        now,
                        now,
                    ),
                )

    def save_error(
        self,
        request_id: str,
        input_url: str,
        region_hint: str,
        error_code: str,
        error_message: str,
        track_id: int | None = None,
        run_source: str = "manual",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO snapshots (
                    request_id, status, region_hint, input_url, extracted_at_utc, cache_hit,
                    error_code, error_message, track_id, run_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    "error",
                    region_hint,
                    input_url,
                    _utc_now_iso(),
                    0,
                    error_code,
                    error_message,
                    track_id,
                    run_source,
                ),
            )

    def create_track_job(
        self,
        url: str,
        region_hint: str,
        interval_hours: float,
        duration_days: float,
        start_immediately: bool = True,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        end_at = now + timedelta(days=duration_days)
        next_run_at = now if start_immediately else now + timedelta(hours=interval_hours)
        now_iso = now.isoformat()

        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO track_jobs (
                    url, region_hint, interval_hours, duration_days, status,
                    start_at_utc, end_at_utc, next_run_at_utc, last_run_at_utc,
                    total_runs, success_runs, failed_runs, last_error_code, last_error_message,
                    created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    url,
                    region_hint,
                    interval_hours,
                    duration_days,
                    "active",
                    now_iso,
                    end_at.isoformat(),
                    next_run_at.isoformat(),
                    None,
                    0,
                    0,
                    0,
                    None,
                    None,
                    now_iso,
                    now_iso,
                ),
            )
            job_id = cursor.lastrowid
        return self.get_track_job(int(job_id)) or {}

    def get_track_job(self, job_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM track_jobs
                WHERE id = ?
                """,
                (job_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_track_jobs(self, limit: int = 100) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 500))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM track_jobs
                ORDER BY id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def stop_track_job(self, job_id: int) -> bool:
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE track_jobs
                SET status = 'stopped',
                    updated_at_utc = ?
                WHERE id = ? AND status != 'stopped'
                """,
                (now_iso, job_id),
            )
            return cursor.rowcount > 0

    def mark_expired_jobs_completed(self, now_iso: str) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE track_jobs
                SET status = 'completed',
                    updated_at_utc = ?
                WHERE status = 'active'
                  AND end_at_utc <= ?
                """,
                (now_iso, now_iso),
            )
            return cursor.rowcount

    def list_due_track_jobs(self, now_iso: str, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 100))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM track_jobs
                WHERE status = 'active'
                  AND next_run_at_utc <= ?
                  AND end_at_utc > ?
                ORDER BY next_run_at_utc ASC
                LIMIT ?
                """,
                (now_iso, now_iso, safe_limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_track_after_run(
        self,
        job_id: int,
        run_time_iso: str,
        next_run_iso: str | None,
        success: bool,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE track_jobs
                SET
                    last_run_at_utc = ?,
                    next_run_at_utc = COALESCE(?, next_run_at_utc),
                    total_runs = total_runs + 1,
                    success_runs = success_runs + ?,
                    failed_runs = failed_runs + ?,
                    last_error_code = ?,
                    last_error_message = ?,
                    status = CASE
                        WHEN end_at_utc <= ? THEN 'completed'
                        ELSE status
                    END,
                    updated_at_utc = ?
                WHERE id = ?
                """,
                (
                    run_time_iso,
                    next_run_iso,
                    1 if success else 0,
                    0 if success else 1,
                    error_code,
                    error_message,
                    run_time_iso,
                    now_iso,
                    job_id,
                ),
            )

    def force_track_next_run(self, job_id: int, next_run_iso: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE track_jobs
                SET next_run_at_utc = ?,
                    updated_at_utc = ?,
                    status = CASE WHEN status = 'stopped' THEN status ELSE 'active' END
                WHERE id = ?
                """,
                (next_run_iso, _utc_now_iso(), job_id),
            )
            return cursor.rowcount > 0

    def get_track_trend(self, job_id: int, limit: int = 400) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 1000))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    id, status, extracted_at_utc, likes, comments, views, shares, favorites,
                    request_id, input_url, resolved_url, video_id, description,
                    video_cover, video_dynamic_cover, video_duration_seconds, video_width, video_height, video_ratio,
                    error_code, error_message
                FROM snapshots
                WHERE track_id = ?
                ORDER BY extracted_at_utc ASC
                LIMIT ?
                """,
                (job_id, safe_limit),
            ).fetchall()

        points = [dict(row) for row in rows]
        success_points = [p for p in points if p.get("status") == "success"]

        trend_points: list[dict[str, Any]] = []
        baseline = success_points[0] if success_points else None
        prev: dict[str, Any] | None = None

        for p in success_points:
            current = {
                "at_utc": p.get("extracted_at_utc"),
                "views": p.get("views"),
                "likes": p.get("likes"),
                "comments": p.get("comments"),
                "shares": p.get("shares"),
                "favorites": p.get("favorites"),
            }

            if baseline:
                current["delta_from_start"] = {
                    "views": (p.get("views") or 0) - (baseline.get("views") or 0),
                    "likes": (p.get("likes") or 0) - (baseline.get("likes") or 0),
                    "comments": (p.get("comments") or 0) - (baseline.get("comments") or 0),
                    "shares": (p.get("shares") or 0) - (baseline.get("shares") or 0),
                    "favorites": (p.get("favorites") or 0) - (baseline.get("favorites") or 0),
                }
            else:
                current["delta_from_start"] = None

            if prev:
                current["delta_from_prev"] = {
                    "views": (p.get("views") or 0) - (prev.get("views") or 0),
                    "likes": (p.get("likes") or 0) - (prev.get("likes") or 0),
                    "comments": (p.get("comments") or 0) - (prev.get("comments") or 0),
                    "shares": (p.get("shares") or 0) - (prev.get("shares") or 0),
                    "favorites": (p.get("favorites") or 0) - (prev.get("favorites") or 0),
                }
            else:
                current["delta_from_prev"] = None

            trend_points.append(current)
            prev = p

        return {
            "all_snapshots": points,
            "trend_points": trend_points,
        }

    def get_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 500))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    id, request_id, status, region_hint, input_url, resolved_url, video_id,
                    author_unique_id, author_nickname, description, likes, comments, views, shares, favorites,
                    video_cover, video_dynamic_cover, video_duration_seconds, video_width, video_height, video_ratio,
                    create_time_iso_utc, extracted_at_utc, source_script, fetch_method, cache_hit, error_code, error_message,
                    track_id, run_source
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
                "region_hint",
                "input_url",
                "resolved_url",
                "video_id",
                "author_unique_id",
                "author_nickname",
                "description",
                "likes",
                "comments",
                "views",
                "shares",
                "favorites",
                "video_cover",
                "video_dynamic_cover",
                "video_duration_seconds",
                "video_width",
                "video_height",
                "video_ratio",
                "create_time_iso_utc",
                "extracted_at_utc",
                "source_script",
                "fetch_method",
                "cache_hit",
                "error_code",
                "error_message",
                "track_id",
                "run_source",
            ],
        )
        writer.writeheader()
        writer.writerows(records)
        return output.getvalue()
