from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, field_validator

from app.services.history_store import HistoryStore
from app.services.runtime_controls import SlidingWindowRateLimiter, TTLCache
from app.services.tiktok_extractor import (
    TikTokErrorCode,
    TikTokExtractError,
    extract_public_post,
    extract_video_id_hint,
)
from app.services.youtube_extractor import (
    YouTubeErrorCode,
    YouTubeExtractError,
    extract_public_video,
    extract_video_id_hint as extract_youtube_video_id_hint,
)
from app.services.youtube_history_store import YouTubeHistoryStore
from app.services.facebook_extractor import (
    FacebookErrorCode,
    FacebookExtractError,
    extract_public_post as extract_facebook_public_post,
    extract_post_id_hint as extract_facebook_post_id_hint,
)
from app.services.facebook_history_store import FacebookHistoryStore
from app.services.instagram_extractor import (
    InstagramErrorCode,
    InstagramExtractError,
    extract_public_post as extract_instagram_public_post,
    extract_shortcode_hint as extract_instagram_shortcode_hint,
)
from app.services.instagram_history_store import InstagramHistoryStore


APP_TITLE = "TikTok TH Learning Extractor"
BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_FILE = BASE_DIR / "templates" / "index.html"
ICON_FILE = BASE_DIR / "static" / "growth.png"
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR.parent / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)

CACHE_TTL_SECONDS = 600
CACHE_MAX_ENTRIES = 500
RATE_LIMIT_MAX_REQUESTS = 40
RATE_LIMIT_WINDOW_SECONDS = 60
MAX_BATCH_SIZE = 20

TRACK_POLL_SECONDS = 20
TRACK_MAX_DUE_PER_TICK = 5


logging.basicConfig(level=logging.INFO, format="%(message)s")
LOGGER = logging.getLogger("tiktok-extractor")

app = FastAPI(title=APP_TITLE)
history_store = HistoryStore(DATA_DIR / "tiktok_history.db")
youtube_history_store = YouTubeHistoryStore(DATA_DIR / "youtube_history.db")
facebook_history_store = FacebookHistoryStore(DATA_DIR / "facebook_history.db")
instagram_history_store = InstagramHistoryStore(DATA_DIR / "instagram_history.db")
cache = TTLCache(ttl_seconds=CACHE_TTL_SECONDS, max_entries=CACHE_MAX_ENTRIES)
youtube_cache = TTLCache(ttl_seconds=CACHE_TTL_SECONDS, max_entries=CACHE_MAX_ENTRIES)
facebook_cache = TTLCache(ttl_seconds=CACHE_TTL_SECONDS, max_entries=CACHE_MAX_ENTRIES)
instagram_cache = TTLCache(ttl_seconds=CACHE_TTL_SECONDS, max_entries=CACHE_MAX_ENTRIES)
rate_limiter = SlidingWindowRateLimiter(
    max_requests=RATE_LIMIT_MAX_REQUESTS,
    window_seconds=RATE_LIMIT_WINDOW_SECONDS,
)


def _normalize_input_url(value: str) -> str:
    text = (value or "").strip()
    # Allow JSON/CSV-style pasted values like "https://.../",
    text = text.strip("\"'` \t\r\n,;")
    if (text.startswith("[") and text.endswith("]")) or (text.startswith("(") and text.endswith(")")):
        text = text[1:-1].strip()
        text = text.strip("\"'` \t\r\n,;")
    return text


class ExtractRequest(BaseModel):
    url: str = Field(min_length=5)
    region: str = "TH"
    force_refresh: bool = False

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        return value.strip()


class BatchExtractRequest(BaseModel):
    urls: list[str] = Field(default_factory=list)
    region: str = "TH"
    force_refresh: bool = False

    @field_validator("urls")
    @classmethod
    def normalize_urls(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in value:
            text = raw.strip()
            if text:
                cleaned.append(text)
        seen: set[str] = set()
        result: list[str] = []
        for item in cleaned:
            if item not in seen:
                seen.add(item)
                result.append(item)
        return result


class TrackCreateRequest(BaseModel):
    url: str = Field(min_length=5)
    region: str = "TH"
    interval_hours: float = Field(default=12.0, ge=0.25, le=168)
    duration_days: float = Field(default=7.0, ge=0.25, le=30)
    run_immediately: bool = True

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        return value.strip()


class YouTubeExtractRequest(BaseModel):
    url: str = Field(min_length=5)
    force_refresh: bool = False

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        return value.strip()


class YouTubeBatchExtractRequest(BaseModel):
    urls: list[str] = Field(default_factory=list)
    force_refresh: bool = False

    @field_validator("urls")
    @classmethod
    def normalize_urls(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in value:
            text = raw.strip()
            if text:
                cleaned.append(text)
        seen: set[str] = set()
        result: list[str] = []
        for item in cleaned:
            if item not in seen:
                seen.add(item)
                result.append(item)
        return result


class FacebookExtractRequest(BaseModel):
    url: str = Field(min_length=5)
    force_refresh: bool = False

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        return _normalize_input_url(value)


class FacebookBatchExtractRequest(BaseModel):
    urls: list[str] = Field(default_factory=list)
    force_refresh: bool = False

    @field_validator("urls")
    @classmethod
    def normalize_urls(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in value:
            text = _normalize_input_url(raw)
            if text:
                cleaned.append(text)
        seen: set[str] = set()
        result: list[str] = []
        for item in cleaned:
            if item not in seen:
                seen.add(item)
                result.append(item)
        return result


class InstagramExtractRequest(BaseModel):
    url: str = Field(min_length=5)
    force_refresh: bool = False

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        return value.strip()


class InstagramBatchExtractRequest(BaseModel):
    urls: list[str] = Field(default_factory=list)
    force_refresh: bool = False

    @field_validator("urls")
    @classmethod
    def normalize_urls(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in value:
            text = raw.strip()
            if text:
                cleaned.append(text)
        seen: set[str] = set()
        result: list[str] = []
        for item in cleaned:
            if item not in seen:
                seen.add(item)
                result.append(item)
        return result


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _log_event(event: str, **fields: Any) -> None:
    payload = {"ts": _utc_now_iso(), "event": event, **fields}
    LOGGER.info(json.dumps(payload, ensure_ascii=False, default=str))


def _error_payload(request_id: str, exc: TikTokExtractError) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "success": False,
        "error": {
            "code": exc.code,
            "message": exc.message,
        },
        "meta": {"request_id": request_id},
    }
    if exc.details:
        payload["error"]["details"] = exc.details
    return payload


def _youtube_error_payload(request_id: str, exc: YouTubeExtractError) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "success": False,
        "error": {
            "code": exc.code,
            "message": exc.message,
        },
        "meta": {"request_id": request_id},
    }
    if exc.details:
        payload["error"]["details"] = exc.details
    return payload


def _facebook_error_payload(request_id: str, exc: FacebookExtractError) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "success": False,
        "error": {
            "code": exc.code,
            "message": exc.message,
        },
        "meta": {"request_id": request_id},
    }
    if exc.details:
        payload["error"]["details"] = exc.details
    return payload


def _instagram_error_payload(request_id: str, exc: InstagramExtractError) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "success": False,
        "error": {
            "code": exc.code,
            "message": exc.message,
        },
        "meta": {"request_id": request_id},
    }
    if exc.details:
        payload["error"]["details"] = exc.details
    return payload


def _make_cache_key(url: str, region: str) -> str:
    video_id = extract_video_id_hint(url)
    if video_id:
        return f"{region.upper()}::video::{video_id}"
    return f"{region.upper()}::url::{url.strip().lower()}"


def _make_youtube_cache_key(url: str) -> str:
    video_id = extract_youtube_video_id_hint(url)
    if video_id:
        return f"youtube::video::{video_id}"
    return f"youtube::url::{url.strip().lower()}"


def _make_facebook_cache_key(url: str) -> str:
    post_id = extract_facebook_post_id_hint(url)
    if post_id:
        return f"facebook::post::{post_id}"
    return f"facebook::url::{url.strip().lower()}"


def _make_instagram_cache_key(url: str) -> str:
    shortcode = extract_instagram_shortcode_hint(url)
    if shortcode:
        return f"instagram::post::{shortcode}"
    return f"instagram::url::{url.strip().lower()}"


def _parse_urls_from_text(text: str) -> list[str]:
    rows = [line.strip() for line in text.splitlines()]
    return [row for row in rows if row]


def _to_error(exc: Exception) -> TikTokExtractError:
    if isinstance(exc, TikTokExtractError):
        return exc
    message = str(exc).strip()
    if not message:
        message = exc.__class__.__name__
    return TikTokExtractError(
        TikTokErrorCode.INTERNAL,
        f"抓取失败: {message}",
        status_code=500,
        details={"exception_type": exc.__class__.__name__},
    )


def _to_youtube_error(exc: Exception) -> YouTubeExtractError:
    if isinstance(exc, YouTubeExtractError):
        return exc
    message = str(exc).strip()
    if not message:
        message = exc.__class__.__name__
    return YouTubeExtractError(
        YouTubeErrorCode.INTERNAL,
        f"抓取失败: {message}",
        status_code=500,
        details={"exception_type": exc.__class__.__name__},
    )


def _to_facebook_error(exc: Exception) -> FacebookExtractError:
    if isinstance(exc, FacebookExtractError):
        return exc
    message = str(exc).strip()
    if not message:
        message = exc.__class__.__name__
    return FacebookExtractError(
        FacebookErrorCode.INTERNAL,
        f"Extract failed: {message}",
        status_code=500,
        details={"exception_type": exc.__class__.__name__},
    )


def _to_instagram_error(exc: Exception) -> InstagramExtractError:
    if isinstance(exc, InstagramExtractError):
        return exc
    message = str(exc).strip()
    if not message:
        message = exc.__class__.__name__
    return InstagramExtractError(
        InstagramErrorCode.INTERNAL,
        f"Extract failed: {message}",
        status_code=500,
        details={"exception_type": exc.__class__.__name__},
    )


def _load_home_html() -> str:
    if not TEMPLATE_FILE.exists():
        return "<h1>Template file not found</h1>"
    return TEMPLATE_FILE.read_text(encoding="utf-8")


def _rate_limit_or_error(request: Request, tokens: int) -> tuple[str, int]:
    client_ip = _get_client_ip(request)
    allowed, retry_after, remaining = rate_limiter.allow(client_ip, tokens=tokens)
    if not allowed:
        raise TikTokExtractError(
            TikTokErrorCode.RATE_LIMITED,
            f"请求过于频繁，请 {retry_after} 秒后重试。",
            status_code=429,
            details={
                "retry_after_seconds": retry_after,
                "rate_limit_max_requests": RATE_LIMIT_MAX_REQUESTS,
                "rate_limit_window_seconds": RATE_LIMIT_WINDOW_SECONDS,
            },
        )
    return client_ip, remaining


async def _extract_with_cache(
    url: str,
    region: str,
    request_id: str,
    force_refresh: bool,
    track_id: int | None = None,
    run_source: str = "manual",
) -> tuple[dict[str, Any], bool]:
    cache_key = _make_cache_key(url, region)
    if not force_refresh:
        cached = cache.get(cache_key)
        if cached:
            history_store.save_success(
                request_id,
                url,
                cached,
                cache_hit=True,
                track_id=track_id,
                run_source=run_source,
            )
            _log_event(
                "extract.cache_hit",
                request_id=request_id,
                url=url,
                region=region,
                video_id=cached.get("video_id"),
                track_id=track_id,
                run_source=run_source,
            )
            return cached, True

    data = await extract_public_post(url, region=region)
    cache.set(cache_key, data)
    history_store.save_success(
        request_id,
        url,
        data,
        cache_hit=False,
        track_id=track_id,
        run_source=run_source,
    )
    return data, False


async def _extract_youtube_with_cache(
    url: str,
    request_id: str,
    force_refresh: bool,
) -> tuple[dict[str, Any], bool]:
    cache_key = _make_youtube_cache_key(url)
    if not force_refresh:
        cached = youtube_cache.get(cache_key)
        if cached:
            youtube_history_store.save_success(request_id, url, cached, cache_hit=True)
            _log_event(
                "youtube.extract.cache_hit",
                request_id=request_id,
                url=url,
                video_id=cached.get("video_id"),
            )
            return cached, True

    data = await extract_public_video(url)
    youtube_cache.set(cache_key, data)
    youtube_history_store.save_success(request_id, url, data, cache_hit=False)
    return data, False


async def _extract_facebook_with_cache(
    url: str,
    request_id: str,
    force_refresh: bool,
) -> tuple[dict[str, Any], bool]:
    cache_key = _make_facebook_cache_key(url)
    if not force_refresh:
        cached = facebook_cache.get(cache_key)
        if cached:
            facebook_history_store.save_success(request_id, url, cached, cache_hit=True)
            _log_event(
                "facebook.extract.cache_hit",
                request_id=request_id,
                url=url,
                post_id=cached.get("post_id"),
            )
            return cached, True

    data = await extract_facebook_public_post(url)
    facebook_cache.set(cache_key, data)
    facebook_history_store.save_success(request_id, url, data, cache_hit=False)
    return data, False


async def _extract_instagram_with_cache(
    url: str,
    request_id: str,
    force_refresh: bool,
) -> tuple[dict[str, Any], bool]:
    cache_key = _make_instagram_cache_key(url)
    if not force_refresh:
        cached = instagram_cache.get(cache_key)
        if cached:
            instagram_history_store.save_success(request_id, url, cached, cache_hit=True)
            _log_event(
                "instagram.extract.cache_hit",
                request_id=request_id,
                url=url,
                shortcode=cached.get("shortcode"),
            )
            return cached, True

    data = await extract_instagram_public_post(url)
    instagram_cache.set(cache_key, data)
    instagram_history_store.save_success(request_id, url, data, cache_hit=False)
    return data, False


async def _run_track_job_once(job: dict[str, Any], triggered_by: str) -> dict[str, Any]:
    job_id = int(job["id"])
    request_id = f"trk{job_id}-{uuid.uuid4().hex[:8]}"
    run_source = f"track-{triggered_by}"
    run_time = _utc_now()
    run_time_iso = run_time.isoformat()
    end_at = _parse_iso(str(job["end_at_utc"]))
    interval_hours = float(job["interval_hours"])

    if run_time >= end_at:
        history_store.mark_expired_jobs_completed(run_time_iso)
        return {
            "success": False,
            "skipped": True,
            "reason": "expired",
            "request_id": request_id,
        }

    try:
        data, cache_hit = await _extract_with_cache(
            url=str(job["url"]),
            region=str(job["region_hint"]),
            request_id=request_id,
            force_refresh=True,
            track_id=job_id,
            run_source=run_source,
        )
        success = True
        error_code = None
        error_message = None
    except Exception as raw_exc:
        exc = _to_error(raw_exc)
        history_store.save_error(
            request_id,
            str(job["url"]),
            str(job["region_hint"]),
            exc.code,
            exc.message,
            track_id=job_id,
            run_source=run_source,
        )
        data = None
        cache_hit = False
        success = False
        error_code = exc.code
        error_message = exc.message

    next_run = run_time + timedelta(hours=interval_hours)
    next_run_iso = next_run.isoformat() if next_run < end_at else end_at.isoformat()
    history_store.update_track_after_run(
        job_id=job_id,
        run_time_iso=run_time_iso,
        next_run_iso=next_run_iso,
        success=success,
        error_code=error_code,
        error_message=error_message,
    )

    _log_event(
        "track.run",
        request_id=request_id,
        job_id=job_id,
        triggered_by=triggered_by,
        success=success,
        next_run_at_utc=next_run_iso,
        error_code=error_code,
    )
    return {
        "success": success,
        "request_id": request_id,
        "cache_hit": cache_hit,
        "data": data,
        "error_code": error_code,
        "error_message": error_message,
        "next_run_at_utc": next_run_iso,
    }


class TrackScheduler:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._running_job_ids: set[int] = set()

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop())
        _log_event("track.scheduler.start")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            await self._task
        _log_event("track.scheduler.stop")

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._tick()
            except Exception as exc:  # pragma: no cover
                _log_event("track.scheduler.error", error=str(exc))

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=TRACK_POLL_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def _tick(self) -> None:
        now_iso = _utc_now_iso()
        history_store.mark_expired_jobs_completed(now_iso)
        due_jobs = history_store.list_due_track_jobs(now_iso, limit=TRACK_MAX_DUE_PER_TICK)
        if not due_jobs:
            return

        for job in due_jobs:
            job_id = int(job["id"])
            if job_id in self._running_job_ids:
                continue
            self._running_job_ids.add(job_id)
            try:
                await _run_track_job_once(job, triggered_by="scheduler")
            finally:
                self._running_job_ids.discard(job_id)


track_scheduler = TrackScheduler()


@app.on_event("startup")
async def app_startup() -> None:
    await track_scheduler.start()


@app.on_event("shutdown")
async def app_shutdown() -> None:
    await track_scheduler.stop()


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
    request.state.request_id = request_id
    started = time.perf_counter()
    client_ip = _get_client_ip(request)

    try:
        response = await call_next(request)
    except Exception as exc:
        duration_ms = int((time.perf_counter() - started) * 1000)
        _log_event(
            "http.error",
            request_id=request_id,
            method=request.method,
            path=request.url.path,
            client_ip=client_ip,
            duration_ms=duration_ms,
            error=str(exc),
        )
        raise

    duration_ms = int((time.perf_counter() - started) * 1000)
    response.headers["X-Request-Id"] = request_id
    _log_event(
        "http.request",
        request_id=request_id,
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        client_ip=client_ip,
        duration_ms=duration_ms,
    )
    return response


@app.get("/", response_class=HTMLResponse)
def home() -> str:
    return _load_home_html()


@app.get("/growth.png", include_in_schema=False)
def growth_icon() -> Response:
    if ICON_FILE.exists():
        return FileResponse(ICON_FILE, media_type="image/png")
    return Response(status_code=404)


@app.get("/favicon.ico", include_in_schema=False)
def favicon_icon() -> Response:
    if ICON_FILE.exists():
        return FileResponse(ICON_FILE, media_type="image/png")
    return Response(status_code=404)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/image-proxy")
async def image_proxy(url: str = Query(..., min_length=8, max_length=4000)) -> Response:
    target = url.strip()
    parsed = urlparse(target)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host:
        return JSONResponse(
            {"success": False, "error": {"code": "INVALID_URL", "message": "Invalid image URL"}},
            status_code=400,
        )
    if host in {"localhost", "127.0.0.1", "::1"}:
        return JSONResponse(
            {"success": False, "error": {"code": "BLOCKED_HOST", "message": "Blocked host"}},
            status_code=400,
        )

    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    if "instagram.com" in host or "cdninstagram.com" in host:
        headers["Referer"] = "https://www.instagram.com/"
    elif "fbcdn.net" in host or "facebook.com" in host:
        headers["Referer"] = "https://www.facebook.com/"

    timeout = httpx.Timeout(20.0, connect=8.0)
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            upstream = await client.get(target, headers=headers)
    except Exception:
        return JSONResponse(
            {"success": False, "error": {"code": "UPSTREAM_ERROR", "message": "Failed to fetch image"}},
            status_code=502,
        )

    if upstream.status_code >= 400:
        return JSONResponse(
            {
                "success": False,
                "error": {"code": "UPSTREAM_STATUS", "message": f"Upstream returned HTTP {upstream.status_code}"},
            },
            status_code=502,
        )

    content_type = (upstream.headers.get("content-type") or "application/octet-stream").split(";")[0].strip()
    if not content_type.startswith("image/"):
        return JSONResponse(
            {"success": False, "error": {"code": "INVALID_CONTENT", "message": "Upstream content is not an image"}},
            status_code=502,
        )

    return Response(
        content=upstream.content,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.post("/api/youtube/extract")
async def extract_youtube_video(payload: YouTubeExtractRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    started = time.perf_counter()

    try:
        _rate_limit_or_error(request, tokens=1)
        data, cache_hit = await _extract_youtube_with_cache(
            payload.url,
            request_id=request_id,
            force_refresh=payload.force_refresh,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        _log_event(
            "youtube.extract.success",
            request_id=request_id,
            url=payload.url,
            video_id=data.get("video_id"),
            comments=(data.get("stats") or {}).get("comments"),
            cache_hit=cache_hit,
            duration_ms=duration_ms,
        )
        return JSONResponse(
            {
                "success": True,
                "data": data,
                "meta": {
                    "request_id": request_id,
                    "cache_hit": cache_hit,
                    "duration_ms": duration_ms,
                },
            }
        )
    except Exception as raw_exc:
        exc = _to_youtube_error(raw_exc)
        youtube_history_store.save_error(request_id, payload.url, exc.code, exc.message)
        _log_event(
            "youtube.extract.error",
            request_id=request_id,
            url=payload.url,
            error_code=exc.code,
            error_message=exc.message,
        )
        return JSONResponse(_youtube_error_payload(request_id, exc), status_code=exc.status_code)


@app.post("/api/youtube/extract-batch")
async def extract_youtube_batch(payload: YouTubeBatchExtractRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    urls = payload.urls
    if not urls:
        urls = _parse_urls_from_text((request.query_params.get("urls") or ""))

    if not urls:
        exc = YouTubeExtractError(
            YouTubeErrorCode.INVALID_URL,
            "请至少输入一条 YouTube 视频链接。",
            status_code=400,
        )
        return JSONResponse(_youtube_error_payload(request_id, exc), status_code=exc.status_code)

    if len(urls) > MAX_BATCH_SIZE:
        exc = YouTubeExtractError(
            YouTubeErrorCode.INVALID_URL,
            f"单次最多处理 {MAX_BATCH_SIZE} 条链接。",
            status_code=400,
            details={"max_batch_size": MAX_BATCH_SIZE},
        )
        return JSONResponse(_youtube_error_payload(request_id, exc), status_code=exc.status_code)

    try:
        _rate_limit_or_error(request, tokens=len(urls))
    except TikTokExtractError as exc:
        yt_exc = YouTubeExtractError(exc.code, exc.message, status_code=exc.status_code, details=exc.details)
        return JSONResponse(_youtube_error_payload(request_id, yt_exc), status_code=yt_exc.status_code)

    semaphore = asyncio.Semaphore(3)

    async def worker(url: str) -> dict[str, Any]:
        async with semaphore:
            try:
                data, cache_hit = await _extract_youtube_with_cache(
                    url=url,
                    request_id=request_id,
                    force_refresh=payload.force_refresh,
                )
                return {
                    "url": url,
                    "success": True,
                    "cache_hit": cache_hit,
                    "data": data,
                }
            except Exception as raw_exc:
                exc = _to_youtube_error(raw_exc)
                youtube_history_store.save_error(request_id, url, exc.code, exc.message)
                return {
                    "url": url,
                    "success": False,
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    },
                }

    started = time.perf_counter()
    results = await asyncio.gather(*(worker(url) for url in urls))
    duration_ms = int((time.perf_counter() - started) * 1000)

    success_count = sum(1 for item in results if item["success"])
    fail_count = len(results) - success_count
    _log_event(
        "youtube.extract.batch",
        request_id=request_id,
        total=len(urls),
        success=success_count,
        failed=fail_count,
        duration_ms=duration_ms,
    )

    return JSONResponse(
        {
            "success": True,
            "data": {
                "results": results,
                "summary": {
                    "total": len(urls),
                    "success": success_count,
                    "failed": fail_count,
                },
            },
            "meta": {
                "request_id": request_id,
                "duration_ms": duration_ms,
            },
        }
    )


@app.get("/api/youtube/history")
def get_youtube_history(request: Request, limit: int = Query(default=20, ge=1, le=500)) -> JSONResponse:
    request_id = request.state.request_id
    rows = youtube_history_store.get_recent(limit=limit)
    return JSONResponse(
        {
            "success": True,
            "data": rows,
            "meta": {
                "request_id": request_id,
                "count": len(rows),
            },
        }
    )


@app.get("/api/youtube/history.csv")
def export_youtube_history_csv(request: Request, limit: int = Query(default=200, ge=1, le=2000)) -> Response:
    request_id = request.state.request_id
    csv_data = youtube_history_store.export_recent_csv(limit=limit)
    filename = f"youtube_history_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_data,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Request-Id": request_id,
        },
    )


@app.post("/api/facebook/extract")
async def extract_facebook_post(payload: FacebookExtractRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    started = time.perf_counter()

    try:
        _rate_limit_or_error(request, tokens=1)
        data, cache_hit = await _extract_facebook_with_cache(
            payload.url,
            request_id=request_id,
            force_refresh=payload.force_refresh,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        _log_event(
            "facebook.extract.success",
            request_id=request_id,
            url=payload.url,
            post_id=data.get("post_id"),
            cache_hit=cache_hit,
            duration_ms=duration_ms,
        )
        return JSONResponse(
            {
                "success": True,
                "data": data,
                "meta": {
                    "request_id": request_id,
                    "cache_hit": cache_hit,
                    "duration_ms": duration_ms,
                },
            }
        )
    except Exception as raw_exc:
        exc = _to_facebook_error(raw_exc)
        facebook_history_store.save_error(request_id, payload.url, exc.code, exc.message)
        _log_event(
            "facebook.extract.error",
            request_id=request_id,
            url=payload.url,
            error_code=exc.code,
            error_message=exc.message,
        )
        return JSONResponse(_facebook_error_payload(request_id, exc), status_code=exc.status_code)


@app.post("/api/facebook/extract-batch")
async def extract_facebook_batch(payload: FacebookBatchExtractRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    urls = payload.urls
    if not urls:
        urls = _parse_urls_from_text((request.query_params.get("urls") or ""))

    if not urls:
        exc = FacebookExtractError(
            FacebookErrorCode.INVALID_URL,
            "Please input at least one Facebook post URL.",
            status_code=400,
        )
        return JSONResponse(_facebook_error_payload(request_id, exc), status_code=exc.status_code)

    if len(urls) > MAX_BATCH_SIZE:
        exc = FacebookExtractError(
            FacebookErrorCode.INVALID_URL,
            f"Batch limit exceeded. Max {MAX_BATCH_SIZE} URLs per request.",
            status_code=400,
            details={"max_batch_size": MAX_BATCH_SIZE},
        )
        return JSONResponse(_facebook_error_payload(request_id, exc), status_code=exc.status_code)

    try:
        _rate_limit_or_error(request, tokens=len(urls))
    except TikTokExtractError as exc:
        fb_exc = FacebookExtractError(exc.code, exc.message, status_code=exc.status_code, details=exc.details)
        return JSONResponse(_facebook_error_payload(request_id, fb_exc), status_code=fb_exc.status_code)

    semaphore = asyncio.Semaphore(3)

    async def worker(url: str) -> dict[str, Any]:
        async with semaphore:
            try:
                data, cache_hit = await _extract_facebook_with_cache(
                    url=url,
                    request_id=request_id,
                    force_refresh=payload.force_refresh,
                )
                return {
                    "url": url,
                    "success": True,
                    "cache_hit": cache_hit,
                    "data": data,
                }
            except Exception as raw_exc:
                exc = _to_facebook_error(raw_exc)
                facebook_history_store.save_error(request_id, url, exc.code, exc.message)
                return {
                    "url": url,
                    "success": False,
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    },
                }

    started = time.perf_counter()
    results = await asyncio.gather(*(worker(url) for url in urls))
    duration_ms = int((time.perf_counter() - started) * 1000)

    success_count = sum(1 for item in results if item["success"])
    fail_count = len(results) - success_count
    _log_event(
        "facebook.extract.batch",
        request_id=request_id,
        total=len(urls),
        success=success_count,
        failed=fail_count,
        duration_ms=duration_ms,
    )

    return JSONResponse(
        {
            "success": True,
            "data": {
                "results": results,
                "summary": {
                    "total": len(urls),
                    "success": success_count,
                    "failed": fail_count,
                },
            },
            "meta": {
                "request_id": request_id,
                "duration_ms": duration_ms,
            },
        }
    )


@app.get("/api/facebook/history")
def get_facebook_history(request: Request, limit: int = Query(default=20, ge=1, le=500)) -> JSONResponse:
    request_id = request.state.request_id
    rows = facebook_history_store.get_recent(limit=limit)
    return JSONResponse(
        {
            "success": True,
            "data": rows,
            "meta": {
                "request_id": request_id,
                "count": len(rows),
            },
        }
    )


@app.get("/api/facebook/history.csv")
def export_facebook_history_csv(request: Request, limit: int = Query(default=200, ge=1, le=2000)) -> Response:
    request_id = request.state.request_id
    csv_data = facebook_history_store.export_recent_csv(limit=limit)
    filename = f"facebook_history_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_data,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Request-Id": request_id,
        },
    )


@app.post("/api/instagram/extract")
async def extract_instagram_post(payload: InstagramExtractRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    started = time.perf_counter()

    try:
        _rate_limit_or_error(request, tokens=1)
        data, cache_hit = await _extract_instagram_with_cache(
            payload.url,
            request_id=request_id,
            force_refresh=payload.force_refresh,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        _log_event(
            "instagram.extract.success",
            request_id=request_id,
            url=payload.url,
            shortcode=data.get("shortcode"),
            cache_hit=cache_hit,
            duration_ms=duration_ms,
        )
        return JSONResponse(
            {
                "success": True,
                "data": data,
                "meta": {
                    "request_id": request_id,
                    "cache_hit": cache_hit,
                    "duration_ms": duration_ms,
                },
            }
        )
    except Exception as raw_exc:
        exc = _to_instagram_error(raw_exc)
        instagram_history_store.save_error(request_id, payload.url, exc.code, exc.message)
        _log_event(
            "instagram.extract.error",
            request_id=request_id,
            url=payload.url,
            error_code=exc.code,
            error_message=exc.message,
        )
        return JSONResponse(_instagram_error_payload(request_id, exc), status_code=exc.status_code)


@app.post("/api/instagram/extract-batch")
async def extract_instagram_batch(payload: InstagramBatchExtractRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    urls = payload.urls
    if not urls:
        urls = _parse_urls_from_text((request.query_params.get("urls") or ""))

    if not urls:
        exc = InstagramExtractError(
            InstagramErrorCode.INVALID_URL,
            "Please input at least one Instagram post URL.",
            status_code=400,
        )
        return JSONResponse(_instagram_error_payload(request_id, exc), status_code=exc.status_code)

    if len(urls) > MAX_BATCH_SIZE:
        exc = InstagramExtractError(
            InstagramErrorCode.INVALID_URL,
            f"Batch limit exceeded. Max {MAX_BATCH_SIZE} URLs per request.",
            status_code=400,
            details={"max_batch_size": MAX_BATCH_SIZE},
        )
        return JSONResponse(_instagram_error_payload(request_id, exc), status_code=exc.status_code)

    try:
        _rate_limit_or_error(request, tokens=len(urls))
    except TikTokExtractError as exc:
        ig_exc = InstagramExtractError(exc.code, exc.message, status_code=exc.status_code, details=exc.details)
        return JSONResponse(_instagram_error_payload(request_id, ig_exc), status_code=ig_exc.status_code)

    semaphore = asyncio.Semaphore(3)

    async def worker(url: str) -> dict[str, Any]:
        async with semaphore:
            try:
                data, cache_hit = await _extract_instagram_with_cache(
                    url=url,
                    request_id=request_id,
                    force_refresh=payload.force_refresh,
                )
                return {
                    "url": url,
                    "success": True,
                    "cache_hit": cache_hit,
                    "data": data,
                }
            except Exception as raw_exc:
                exc = _to_instagram_error(raw_exc)
                instagram_history_store.save_error(request_id, url, exc.code, exc.message)
                return {
                    "url": url,
                    "success": False,
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    },
                }

    started = time.perf_counter()
    results = await asyncio.gather(*(worker(url) for url in urls))
    duration_ms = int((time.perf_counter() - started) * 1000)

    success_count = sum(1 for item in results if item["success"])
    fail_count = len(results) - success_count
    _log_event(
        "instagram.extract.batch",
        request_id=request_id,
        total=len(urls),
        success=success_count,
        failed=fail_count,
        duration_ms=duration_ms,
    )

    return JSONResponse(
        {
            "success": True,
            "data": {
                "results": results,
                "summary": {
                    "total": len(urls),
                    "success": success_count,
                    "failed": fail_count,
                },
            },
            "meta": {
                "request_id": request_id,
                "duration_ms": duration_ms,
            },
        }
    )


@app.get("/api/instagram/history")
def get_instagram_history(request: Request, limit: int = Query(default=20, ge=1, le=500)) -> JSONResponse:
    request_id = request.state.request_id
    rows = instagram_history_store.get_recent(limit=limit)
    return JSONResponse(
        {
            "success": True,
            "data": rows,
            "meta": {
                "request_id": request_id,
                "count": len(rows),
            },
        }
    )


@app.get("/api/instagram/history.csv")
def export_instagram_history_csv(request: Request, limit: int = Query(default=200, ge=1, le=2000)) -> Response:
    request_id = request.state.request_id
    csv_data = instagram_history_store.export_recent_csv(limit=limit)
    filename = f"instagram_history_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_data,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Request-Id": request_id,
        },
    )


@app.post("/api/tiktok/extract")
async def extract_tiktok_post(payload: ExtractRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    started = time.perf_counter()

    try:
        _rate_limit_or_error(request, tokens=1)
        data, cache_hit = await _extract_with_cache(
            payload.url,
            payload.region,
            request_id=request_id,
            force_refresh=payload.force_refresh,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        _log_event(
            "extract.success",
            request_id=request_id,
            url=payload.url,
            video_id=data.get("video_id"),
            cache_hit=cache_hit,
            fetch_method=data.get("fetch_method"),
            quality_score=data.get("quality_score"),
            duration_ms=duration_ms,
        )
        return JSONResponse(
            {
                "success": True,
                "data": data,
                "meta": {
                    "request_id": request_id,
                    "cache_hit": cache_hit,
                    "duration_ms": duration_ms,
                },
            }
        )
    except Exception as raw_exc:
        exc = _to_error(raw_exc)
        history_store.save_error(request_id, payload.url, payload.region, exc.code, exc.message)
        _log_event(
            "extract.error",
            request_id=request_id,
            url=payload.url,
            error_code=exc.code,
            error_message=exc.message,
        )
        return JSONResponse(_error_payload(request_id, exc), status_code=exc.status_code)


@app.post("/api/tiktok/extract-batch")
async def extract_tiktok_batch(payload: BatchExtractRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    urls = payload.urls
    if not urls:
        urls = _parse_urls_from_text((request.query_params.get("urls") or ""))

    if not urls:
        exc = TikTokExtractError(
            TikTokErrorCode.INVALID_URL,
            "请至少输入一条 TikTok 帖子链接。",
            status_code=400,
        )
        return JSONResponse(_error_payload(request_id, exc), status_code=exc.status_code)

    if len(urls) > MAX_BATCH_SIZE:
        exc = TikTokExtractError(
            TikTokErrorCode.INVALID_URL,
            f"单次最多处理 {MAX_BATCH_SIZE} 条链接。",
            status_code=400,
            details={"max_batch_size": MAX_BATCH_SIZE},
        )
        return JSONResponse(_error_payload(request_id, exc), status_code=exc.status_code)

    try:
        _rate_limit_or_error(request, tokens=len(urls))
    except TikTokExtractError as exc:
        return JSONResponse(_error_payload(request_id, exc), status_code=exc.status_code)

    semaphore = asyncio.Semaphore(3)

    async def worker(url: str) -> dict[str, Any]:
        async with semaphore:
            try:
                data, cache_hit = await _extract_with_cache(
                    url=url,
                    region=payload.region,
                    request_id=request_id,
                    force_refresh=payload.force_refresh,
                )
                return {
                    "url": url,
                    "success": True,
                    "cache_hit": cache_hit,
                    "data": data,
                }
            except Exception as raw_exc:
                exc = _to_error(raw_exc)
                history_store.save_error(request_id, url, payload.region, exc.code, exc.message)
                return {
                    "url": url,
                    "success": False,
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    },
                }

    started = time.perf_counter()
    results = await asyncio.gather(*(worker(url) for url in urls))
    duration_ms = int((time.perf_counter() - started) * 1000)

    success_count = sum(1 for item in results if item["success"])
    fail_count = len(results) - success_count
    _log_event(
        "extract.batch",
        request_id=request_id,
        total=len(urls),
        success=success_count,
        failed=fail_count,
        duration_ms=duration_ms,
    )

    return JSONResponse(
        {
            "success": True,
            "data": {
                "results": results,
                "summary": {
                    "total": len(urls),
                    "success": success_count,
                    "failed": fail_count,
                },
            },
            "meta": {
                "request_id": request_id,
                "duration_ms": duration_ms,
            },
        }
    )


@app.post("/api/tiktok/tracks")
async def create_track(payload: TrackCreateRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    try:
        _rate_limit_or_error(request, tokens=1)
        job = history_store.create_track_job(
            url=payload.url,
            region_hint=payload.region,
            interval_hours=payload.interval_hours,
            duration_days=payload.duration_days,
            start_immediately=payload.run_immediately,
        )

        initial_run = None
        if payload.run_immediately:
            initial_run = await _run_track_job_once(job, triggered_by="create")
            job = history_store.get_track_job(int(job["id"])) or job

        return JSONResponse(
            {
                "success": True,
                "data": {
                    "job": job,
                    "initial_run": initial_run,
                },
                "meta": {"request_id": request_id},
            }
        )
    except Exception as raw_exc:
        exc = _to_error(raw_exc)
        return JSONResponse(_error_payload(request_id, exc), status_code=exc.status_code)


@app.get("/api/tiktok/tracks")
def list_tracks(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    status: str | None = Query(default=None),
) -> JSONResponse:
    request_id = request.state.request_id
    jobs = history_store.list_track_jobs(limit=limit)
    if status:
        jobs = [j for j in jobs if str(j.get("status")) == status]
    return JSONResponse(
        {
            "success": True,
            "data": jobs,
            "meta": {"request_id": request_id, "count": len(jobs)},
        }
    )


@app.post("/api/tiktok/tracks/{job_id}/run-now")
async def run_track_now(job_id: int, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    job = history_store.get_track_job(job_id)
    if not job:
        exc = TikTokExtractError(TikTokErrorCode.NOT_FOUND, "Track job not found.", status_code=404)
        return JSONResponse(_error_payload(request_id, exc), status_code=exc.status_code)

    result = await _run_track_job_once(job, triggered_by="manual")
    latest = history_store.get_track_job(job_id) or job
    return JSONResponse(
        {
            "success": True,
            "data": {
                "job": latest,
                "run_result": result,
            },
            "meta": {"request_id": request_id},
        }
    )


@app.post("/api/tiktok/tracks/{job_id}/stop")
def stop_track(job_id: int, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    changed = history_store.stop_track_job(job_id)
    if not changed:
        exc = TikTokExtractError(TikTokErrorCode.NOT_FOUND, "Track job not found or already stopped.", status_code=404)
        return JSONResponse(_error_payload(request_id, exc), status_code=exc.status_code)
    job = history_store.get_track_job(job_id)
    return JSONResponse(
        {
            "success": True,
            "data": job,
            "meta": {"request_id": request_id},
        }
    )


@app.get("/api/tiktok/tracks/{job_id}/trend")
def get_track_trend(
    job_id: int,
    request: Request,
    limit: int = Query(default=400, ge=1, le=2000),
) -> JSONResponse:
    request_id = request.state.request_id
    job = history_store.get_track_job(job_id)
    if not job:
        exc = TikTokExtractError(TikTokErrorCode.NOT_FOUND, "Track job not found.", status_code=404)
        return JSONResponse(_error_payload(request_id, exc), status_code=exc.status_code)

    trend = history_store.get_track_trend(job_id=job_id, limit=limit)
    return JSONResponse(
        {
            "success": True,
            "data": {
                "job": job,
                "trend": trend,
            },
            "meta": {"request_id": request_id},
        }
    )


@app.get("/api/tiktok/history")
def get_history(request: Request, limit: int = Query(default=20, ge=1, le=500)) -> JSONResponse:
    request_id = request.state.request_id
    rows = history_store.get_recent(limit=limit)
    return JSONResponse(
        {
            "success": True,
            "data": rows,
            "meta": {
                "request_id": request_id,
                "count": len(rows),
            },
        }
    )


@app.get("/api/tiktok/history.csv")
def export_history_csv(request: Request, limit: int = Query(default=200, ge=1, le=2000)) -> Response:
    request_id = request.state.request_id
    csv_data = history_store.export_recent_csv(limit=limit)
    filename = f"tiktok_history_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_data,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Request-Id": request_id,
        },
    )
