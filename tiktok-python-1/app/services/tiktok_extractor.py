from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from bs4 import BeautifulSoup


SCRIPT_IDS = (
    "__UNIVERSAL_DATA_FOR_REHYDRATION__",
    "SIGI_STATE",
    "__NEXT_DATA__",
)

SUPPORTED_REGIONS = {"TH", "US", "SG", "ID", "MY", "VN"}
TIKTOK_HOST_PATTERN = re.compile(r"(^|\.)tiktok\.com$", re.IGNORECASE)
VIDEO_ID_PATTERN = re.compile(r"/video/(\d+)")
AUTHOR_HANDLE_PATTERN = re.compile(r"/@([^/?#]+)")


class TikTokErrorCode:
    INVALID_URL = "INVALID_URL"
    NOT_POST_URL = "NOT_POST_URL"
    NOT_FOUND = "NOT_FOUND"
    REGION_BLOCKED = "REGION_BLOCKED"
    RISK_BLOCKED = "RISK_BLOCKED"
    PARSE_FAILED = "PARSE_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL = "INTERNAL"


@dataclass
class TikTokExtractError(RuntimeError):
    code: str
    message: str
    status_code: int = 400
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.message


def extract_video_id_hint(url: str) -> str | None:
    match = VIDEO_ID_PATTERN.search(url)
    return match.group(1) if match else None


def extract_author_handle_hint(url: str) -> str | None:
    if not url:
        return None
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return None
    path = unquote(parsed.path or "")
    match = AUTHOR_HANDLE_PATTERN.search(path)
    if not match:
        return None
    handle = (match.group(1) or "").strip().lstrip("@")
    return handle or None


def _normalize_region(region: str | None) -> str:
    if not region:
        return "TH"
    upper = region.upper()
    return upper if upper in SUPPORTED_REGIONS else "TH"


def _validate_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)

    if parsed.scheme not in {"http", "https"}:
        raise TikTokExtractError(
            TikTokErrorCode.INVALID_URL,
            "Invalid URL format. Please use a full http/https TikTok link.",
            status_code=400,
        )

    host = (parsed.hostname or "").lower()
    if not (TIKTOK_HOST_PATTERN.search(host) or host in {"vt.tiktok.com", "vm.tiktok.com"}):
        raise TikTokExtractError(
            TikTokErrorCode.INVALID_URL,
            "Only TikTok URLs are supported.",
            status_code=400,
        )

    return cleaned


def _headers_for_region(region: str) -> dict[str, str]:
    accept_language = "th-TH,th;q=0.9,en-US;q=0.8,en;q=0.7" if region == "TH" else "en-US,en;q=0.9"
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": accept_language,
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }


def _challenge_detected(html: str) -> bool:
    lowered = html.lower()
    markers = (
        "captcha",
        "verify to continue",
        "security check",
        "robot check",
        "secsdk-captcha",
    )
    return any(marker in lowered for marker in markers)


async def _fetch_html_httpx(url: str, region: str) -> tuple[str, str]:
    headers = _headers_for_region(region)
    timeout = httpx.Timeout(25.0, connect=10.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        response = await client.get(url, headers=headers)

    if response.status_code >= 400:
        raise TikTokExtractError(
            TikTokErrorCode.INTERNAL,
            f"TikTok returned HTTP {response.status_code}.",
            status_code=502,
            details={"status_code": response.status_code},
        )

    return str(response.url), response.text


async def _fetch_html_playwright(url: str, region: str) -> tuple[str, str]:
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright
    except Exception as exc:  # pragma: no cover
        raise TikTokExtractError(
            TikTokErrorCode.PARSE_FAILED,
            "Playwright fallback is unavailable. Install playwright and chromium first.",
            status_code=503,
            details={"hint": "pip install playwright && playwright install chromium"},
        ) from exc

    headers = _headers_for_region(region)
    locale = "th-TH" if region == "TH" else "en-US"

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                locale=locale,
                user_agent=headers["User-Agent"],
                extra_http_headers={
                    "Accept-Language": headers["Accept-Language"],
                    "Cache-Control": "no-cache",
                    "Pragma": "no-cache",
                },
            )
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(1200)
            html = await page.content()
            final_url = page.url
            await context.close()
            await browser.close()
            return final_url, html
    except (PlaywrightError, NotImplementedError, OSError, RuntimeError) as exc:  # pragma: no cover
        raise TikTokExtractError(
            TikTokErrorCode.PARSE_FAILED,
            "Playwright fallback failed at runtime.",
            status_code=502,
            details={"error": str(exc)},
        ) from exc
    except Exception as exc:  # pragma: no cover
        raise TikTokExtractError(
            TikTokErrorCode.PARSE_FAILED,
            "Playwright fallback failed at runtime.",
            status_code=502,
            details={"error": str(exc) or exc.__class__.__name__},
        ) from exc


def _load_script_json(html: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    blobs: dict[str, Any] = {}

    for script_id in SCRIPT_IDS:
        script_tag = soup.find("script", id=script_id)
        if not script_tag:
            continue

        text = (script_tag.string or script_tag.get_text() or "").strip()
        if not text:
            continue

        try:
            blobs[script_id] = json.loads(text)
        except json.JSONDecodeError:
            continue

    # Fallback: many TikTok pages inline JSON via assignment scripts without stable script ids.
    marker_map: dict[str, tuple[str, ...]] = {
        "__UNIVERSAL_DATA_FOR_REHYDRATION__": (
            "__UNIVERSAL_DATA_FOR_REHYDRATION__",
            "window.__UNIVERSAL_DATA_FOR_REHYDRATION__",
            "window['__UNIVERSAL_DATA_FOR_REHYDRATION__']",
            'window["__UNIVERSAL_DATA_FOR_REHYDRATION__"]',
        ),
        "SIGI_STATE": (
            "SIGI_STATE",
            "window.SIGI_STATE",
            "window['SIGI_STATE']",
            'window["SIGI_STATE"]',
        ),
        "__NEXT_DATA__": (
            "__NEXT_DATA__",
            "window.__NEXT_DATA__",
            "window['__NEXT_DATA__']",
            'window["__NEXT_DATA__"]',
        ),
    }

    def _extract_balanced_json_from_text(text: str, marker: str) -> dict[str, Any] | None:
        pos = text.find(marker)
        if pos < 0:
            return None
        brace_start = text.find("{", pos)
        if brace_start < 0:
            return None
        depth = 0
        in_str = False
        esc = False
        end = -1
        for i in range(brace_start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end <= brace_start:
            return None
        raw = text[brace_start : end + 1]
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    script_texts = [(node.string or node.get_text() or "") for node in soup.find_all("script")]
    script_texts.append(html)
    for source_text in script_texts:
        if not source_text:
            continue
        for source_name, markers in marker_map.items():
            if source_name in blobs:
                continue
            for marker in markers:
                parsed = _extract_balanced_json_from_text(source_text, marker)
                if parsed is not None:
                    blobs[source_name] = parsed
                    break

    return blobs


def _extract_meta_content(soup: BeautifulSoup, key: str, value: str) -> str | None:
    node = soup.find("meta", attrs={key: value})
    if not node:
        return None
    content = str(node.get("content") or "").strip()
    return content or None


def _build_meta_fallback_result(
    *,
    validated_url: str,
    resolved_url: str,
    html: str,
    normalized_region: str,
    attempts: list[dict[str, Any]],
    fetch_method: str,
) -> dict[str, Any] | None:
    video_id = extract_video_id_hint(resolved_url) or extract_video_id_hint(validated_url) or _extract_video_id_from_html(html)
    if not video_id:
        return None

    soup = BeautifulSoup(html, "html.parser")
    title = (
        _extract_meta_content(soup, "property", "og:title")
        or _extract_meta_content(soup, "name", "twitter:title")
        or (soup.title.get_text(strip=True) if soup.title else None)
    )
    description = (
        _extract_meta_content(soup, "property", "og:description")
        or _extract_meta_content(soup, "name", "twitter:description")
        or _extract_meta_content(soup, "name", "description")
        or title
    )
    cover = _extract_meta_content(soup, "property", "og:image") or _extract_meta_content(soup, "name", "twitter:image")

    author_unique_id = extract_author_handle_hint(resolved_url) or extract_author_handle_hint(validated_url)
    author_name = author_unique_id or None

    quality_score = 0
    if description:
        quality_score += 1
    if cover:
        quality_score += 1
    if author_unique_id:
        quality_score += 1
    if video_id:
        quality_score += 1
    if quality_score < 2:
        return None

    return {
        "region_hint": normalized_region,
        "input_url": validated_url,
        "resolved_url": resolved_url,
        "video_id": video_id,
        "description": description,
        "create_time_unix": None,
        "create_time_iso_utc": None,
        "stats": {
            "likes": None,
            "comments": None,
            "views": None,
            "shares": None,
            "favorites": None,
        },
        "author": {
            "id": None,
            "unique_id": author_unique_id,
            "nickname": author_name,
            "avatar_url": None,
            "followers": None,
            "likes_received": None,
            "videos": None,
        },
        "video": {
            "duration_seconds": None,
            "width": None,
            "height": None,
            "ratio": None,
            "cover": cover,
            "dynamic_cover": None,
            "play_url": None,
            "download_url": None,
        },
        "source_script": "meta-fallback",
        "fetch_method": f"{fetch_method}+meta-fallback",
        "quality_score": quality_score,
        "attempts": attempts,
        "extracted_at_utc": datetime.now(tz=timezone.utc).isoformat(),
    }


def _extract_video_id_from_html(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    candidate_urls: list[str] = []

    canonical = soup.find("link", rel=lambda value: value and "canonical" in str(value).lower())
    if canonical and canonical.get("href"):
        candidate_urls.append(str(canonical["href"]))

    for key, value in (
        ("property", "og:url"),
        ("property", "al:ios:url"),
        ("property", "al:android:url"),
        ("name", "twitter:url"),
    ):
        tag = soup.find("meta", attrs={key: value})
        if tag and tag.get("content"):
            candidate_urls.append(str(tag["content"]))

    for candidate in candidate_urls:
        video_id = extract_video_id_hint(candidate)
        if video_id:
            return video_id

    regex_patterns = (
        r'"videoId"\s*:\s*"(\d+)"',
        r'"itemId"\s*:\s*"(\d+)"',
        r'"aweme_id"\s*:\s*"(\d+)"',
    )
    for pattern in regex_patterns:
        match = re.search(pattern, html)
        if match:
            return match.group(1)

    return None


def _looks_like_item(item: dict[str, Any]) -> bool:
    stats = item.get("stats")
    if not isinstance(stats, dict):
        return False

    stat_keys = {"diggCount", "likeCount", "commentCount", "playCount", "viewCount", "shareCount"}
    return any(key in stats for key in stat_keys)


def _collect_item_candidates(node: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(node, dict):
        item_struct = node.get("itemStruct")
        if isinstance(item_struct, dict):
            out.append(item_struct)

        item_module = node.get("ItemModule")
        if isinstance(item_module, dict):
            for value in item_module.values():
                if isinstance(value, dict):
                    out.append(value)

        if _looks_like_item(node):
            out.append(node)

        for value in node.values():
            _collect_item_candidates(value, out)
        return

    if isinstance(node, list):
        for value in node:
            _collect_item_candidates(value, out)


def _candidate_video_id(item: dict[str, Any]) -> str | None:
    for key in ("id", "itemId", "aweme_id"):
        value = item.get(key)
        if value is not None:
            return str(value)
    return None


def _candidate_score(item: dict[str, Any], expected_video_id: str | None) -> int:
    score = 0
    if _looks_like_item(item):
        score += 4

    current_id = _candidate_video_id(item)
    if current_id:
        score += 1

    if expected_video_id and current_id == expected_video_id:
        score += 8

    if item.get("desc"):
        score += 1

    if isinstance(item.get("video"), dict):
        score += 1

    return score


def _select_best_item(blobs: dict[str, Any], expected_video_id: str | None) -> tuple[dict[str, Any], str]:
    best_item: dict[str, Any] | None = None
    best_source = ""
    best_score = -1

    for source_name, payload in blobs.items():
        candidates: list[dict[str, Any]] = []
        _collect_item_candidates(payload, candidates)

        for item in candidates:
            score = _candidate_score(item, expected_video_id)
            if score > best_score:
                best_item = item
                best_source = source_name
                best_score = score

    if not best_item or best_score < 4:
        raise TikTokExtractError(
            TikTokErrorCode.PARSE_FAILED,
            "No usable post object was found in page JSON.",
            status_code=502,
        )

    return best_item, best_source


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _to_iso(ts_value: Any) -> str | None:
    ts = _to_int(ts_value)
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _extract_author(item: dict[str, Any]) -> dict[str, Any]:
    author_value = item.get("author")
    author_id = str(item.get("authorId") or "")
    unique_id = ""
    nickname = ""
    avatar_url = ""

    if isinstance(author_value, dict):
        author_id = str(author_value.get("id") or author_id)
        unique_id = str(author_value.get("uniqueId") or author_value.get("secUid") or "")
        nickname = str(author_value.get("nickname") or "")
        avatar_url = str(
            author_value.get("avatarLarger")
            or author_value.get("avatarMedium")
            or author_value.get("avatarThumb")
            or ""
        )
    elif isinstance(author_value, str):
        unique_id = author_value

    author_stats = item.get("authorStats") if isinstance(item.get("authorStats"), dict) else {}

    return {
        "id": author_id or None,
        "unique_id": unique_id or None,
        "nickname": nickname or None,
        "avatar_url": avatar_url or None,
        "followers": _to_int(author_stats.get("followerCount")),
        "likes_received": _to_int(author_stats.get("heartCount")),
        "videos": _to_int(author_stats.get("videoCount")),
    }


def _extract_video(item: dict[str, Any]) -> dict[str, Any]:
    video_value = item.get("video")
    video = video_value if isinstance(video_value, dict) else {}

    return {
        "duration_seconds": _to_int(video.get("duration")),
        "width": _to_int(video.get("width")),
        "height": _to_int(video.get("height")),
        "ratio": video.get("ratio"),
        "cover": video.get("cover"),
        "dynamic_cover": video.get("dynamicCover"),
        "play_url": video.get("playAddr"),
        "download_url": video.get("downloadAddr"),
    }


def _extract_stats(item: dict[str, Any]) -> dict[str, Any]:
    stats_value = item.get("stats")
    stats = stats_value if isinstance(stats_value, dict) else {}
    return {
        "likes": _to_int(stats.get("diggCount") or stats.get("likeCount")),
        "comments": _to_int(stats.get("commentCount")),
        "views": _to_int(stats.get("playCount") or stats.get("viewCount")),
        "shares": _to_int(stats.get("shareCount")),
        "favorites": _to_int(stats.get("collectCount")),
    }


def _quality_check(
    expected_video_id: str | None,
    best_video_id: str | None,
    description: str | None,
    stats: dict[str, Any],
    video: dict[str, Any],
) -> tuple[int, bool]:
    quality_score = 0
    if expected_video_id and best_video_id and expected_video_id == best_video_id:
        quality_score += 2
    if description:
        quality_score += 1
    quality_score += sum(1 for value in stats.values() if value is not None)
    if any((video.get("cover"), video.get("dynamic_cover"), video.get("duration_seconds"))):
        quality_score += 1
    return quality_score, quality_score >= 2


def _is_notfound_url(url: str) -> bool:
    return "notfound" in urlparse(url).path.lower()


def _canonical_post_candidates(url: str) -> list[str]:
    try:
        parsed = urlparse(url)
    except Exception:
        return []
    host = (parsed.hostname or "").lower()
    if not (TIKTOK_HOST_PATTERN.search(host) or host in {"vt.tiktok.com", "vm.tiktok.com"}):
        return []
    video_id = extract_video_id_hint(url)
    if not video_id:
        try:
            query = parse_qs(parsed.query)
        except Exception:
            query = {}
        for key in ("share_item_id", "item_id", "video_id", "aweme_id"):
            value = (query.get(key) or [None])[0]
            if value and str(value).isdigit():
                video_id = str(value)
                break
    author = extract_author_handle_hint(url)
    candidates: list[str] = []
    if video_id and author:
        candidates.append(f"https://www.tiktok.com/@{author}/video/{video_id}")
    if video_id:
        candidates.append(f"https://www.tiktok.com/video/{video_id}")
    base_path = (parsed.path or "").rstrip("/")
    if base_path:
        candidates.append(f"https://www.tiktok.com{base_path}")
    return candidates


def _build_fetch_candidates(url: str) -> list[str]:
    candidates: list[str] = [url]
    candidates.extend(_canonical_post_candidates(url))
    try:
        parsed = urlparse(url)
    except Exception:
        return candidates
    host = (parsed.hostname or "").lower()
    if host not in {"vt.tiktok.com", "vm.tiktok.com"}:
        return candidates
    parts = [p for p in (parsed.path or "").split("/") if p]
    if not parts:
        return candidates
    code = parts[0].strip()
    if not code:
        return candidates
    candidates.extend(
        [
            f"https://www.tiktok.com/t/{code}/",
            f"https://m.tiktok.com/t/{code}/",
        ]
    )
    dedup: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = candidate.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        dedup.append(candidate)
    return dedup


def _attempt_error_message(attempt: dict[str, Any]) -> str | None:
    method = str(attempt.get("method") or "").strip()
    error = str(attempt.get("error") or "").strip()
    if not (method and error):
        return None
    return f"{method}: {error}"


def _summarize_attempt_errors(attempts: list[dict[str, Any]]) -> str:
    seen: set[str] = set()
    errors: list[str] = []
    for attempt in attempts:
        text = _attempt_error_message(attempt)
        if not text:
            continue
        if text in seen:
            continue
        seen.add(text)
        errors.append(text)
        if len(errors) >= 3:
            break
    return "; ".join(errors)


async def _fetch_with_fallback(url: str, region: str) -> tuple[str, str, str, dict[str, Any], list[dict[str, Any]]]:
    attempts: list[dict[str, Any]] = []
    candidates = _build_fetch_candidates(url)
    resolved_url = url
    html = ""
    blobs: dict[str, Any] = {}
    got_http_html = False

    for candidate in candidates:
        try:
            current_url, current_html = await _fetch_html_httpx(candidate, region)
            current_blobs = _load_script_json(current_html)
            attempts.append(
                {
                    "method": "httpx",
                    "candidate_url": candidate,
                    "resolved_url": current_url,
                    "has_blobs": bool(current_blobs),
                }
            )
            resolved_url = current_url
            html = current_html
            blobs = current_blobs
            got_http_html = True
            if current_blobs:
                return resolved_url, html, "httpx", blobs, attempts
        except TikTokExtractError as exc:
            detail_error = str(exc.details.get("error") or "").strip()
            error_text = exc.message
            if detail_error and detail_error not in error_text:
                error_text = f"{error_text} ({detail_error})"
            attempts.append(
                {
                    "method": "httpx",
                    "candidate_url": candidate,
                    "error": error_text,
                    "code": exc.code,
                }
            )
        except Exception as exc:
            attempts.append(
                {
                    "method": "httpx",
                    "candidate_url": candidate,
                    "error": str(exc) or exc.__class__.__name__,
                    "code": TikTokErrorCode.INTERNAL,
                }
            )

    for candidate in candidates:
        try:
            pw_url, pw_html = await _fetch_html_playwright(candidate, region)
            pw_blobs = _load_script_json(pw_html)
            attempts.append(
                {
                    "method": "playwright",
                    "candidate_url": candidate,
                    "resolved_url": pw_url,
                    "has_blobs": bool(pw_blobs),
                }
            )
            return pw_url, pw_html, "playwright", pw_blobs, attempts
        except TikTokExtractError as exc:
            detail_error = str(exc.details.get("error") or "").strip()
            error_text = exc.message
            if detail_error and detail_error not in error_text:
                error_text = f"{error_text} ({detail_error})"
            attempts.append(
                {
                    "method": "playwright",
                    "candidate_url": candidate,
                    "error": error_text,
                    "code": exc.code,
                }
            )
        except Exception as exc:
            attempts.append(
                {
                    "method": "playwright",
                    "candidate_url": candidate,
                    "error": str(exc) or exc.__class__.__name__,
                    "code": TikTokErrorCode.PARSE_FAILED,
                }
            )

    if got_http_html:
        return resolved_url, html, "httpx", blobs, attempts
    summary = _summarize_attempt_errors(attempts)
    message = "TikTok request failed on all fetch candidates."
    if summary:
        message = f"{message} {summary}"
    raise TikTokExtractError(
        TikTokErrorCode.INTERNAL,
        message,
        status_code=502,
        details={"attempts": attempts},
    )


async def extract_public_post(url: str, region: str = "TH") -> dict[str, Any]:
    validated_url = _validate_url(url)
    normalized_region = _normalize_region(region)

    resolved_url, html, fetch_method, blobs, attempts = await _fetch_with_fallback(validated_url, normalized_region)

    if _is_notfound_url(resolved_url):
        raise TikTokExtractError(
            TikTokErrorCode.REGION_BLOCKED,
            f"Resolved URL is notfound: {resolved_url}. This is usually region/network restriction or expired link.",
            status_code=404,
            details={"resolved_url": resolved_url, "attempts": attempts},
        )

    if not blobs:
        if _challenge_detected(html):
            raise TikTokExtractError(
                TikTokErrorCode.RISK_BLOCKED,
                "TikTok challenge/captcha page detected.",
                status_code=429,
                details={"attempts": attempts},
            )
        meta_fallback = _build_meta_fallback_result(
            validated_url=validated_url,
            resolved_url=resolved_url,
            html=html,
            normalized_region=normalized_region,
            attempts=attempts,
            fetch_method=fetch_method,
        )
        if meta_fallback:
            return meta_fallback
        raise TikTokExtractError(
            TikTokErrorCode.PARSE_FAILED,
            "No parseable public JSON script found in page HTML.",
            status_code=502,
            details={"attempts": attempts},
        )

    parsed_input = urlparse(validated_url)
    input_host = (parsed_input.hostname or "").lower()
    input_video_id = extract_video_id_hint(validated_url)
    resolved_video_id = extract_video_id_hint(resolved_url)
    html_video_id = _extract_video_id_from_html(html)
    allow_html_fallback = (
        input_host in {"vt.tiktok.com", "vm.tiktok.com"}
        or "/video/" in parsed_input.path.lower()
        or "/video/" in urlparse(resolved_url).path.lower()
    )

    expected_video_id = input_video_id or resolved_video_id or (html_video_id if allow_html_fallback else None)
    if not expected_video_id:
        raise TikTokExtractError(
            TikTokErrorCode.NOT_POST_URL,
            "This URL does not resolve to a TikTok post. Provide /video/{id} URL or a vt/vm short link.",
            status_code=400,
            details={"input_url": validated_url, "resolved_url": resolved_url},
        )

    best_item, source = _select_best_item(blobs, expected_video_id)
    best_video_id = _candidate_video_id(best_item) or expected_video_id

    if input_video_id and best_video_id and best_video_id != input_video_id:
        raise TikTokExtractError(
            TikTokErrorCode.PARSE_FAILED,
            "Parsed video ID does not match the input post URL.",
            status_code=502,
            details={"expected_video_id": input_video_id, "parsed_video_id": best_video_id},
        )

    created_unix = _to_int(best_item.get("createTime"))
    description = best_item.get("desc") or best_item.get("description")
    stats = _extract_stats(best_item)
    author = _extract_author(best_item)
    if not author.get("unique_id"):
        author["unique_id"] = (
            extract_author_handle_hint(resolved_url)
            or extract_author_handle_hint(validated_url)
            or None
        )
    video = _extract_video(best_item)
    quality_score, passed = _quality_check(expected_video_id, best_video_id, description, stats, video)

    if not passed:
        raise TikTokExtractError(
            TikTokErrorCode.PARSE_FAILED,
            "Parsed result quality is too low (insufficient public fields).",
            status_code=502,
            details={"quality_score": quality_score, "attempts": attempts},
        )

    return {
        "region_hint": normalized_region,
        "input_url": validated_url,
        "resolved_url": resolved_url,
        "video_id": best_video_id,
        "description": description,
        "create_time_unix": created_unix,
        "create_time_iso_utc": _to_iso(created_unix),
        "stats": stats,
        "author": author,
        "video": video,
        "source_script": source,
        "fetch_method": fetch_method,
        "quality_score": quality_score,
        "extracted_at_utc": datetime.now(tz=timezone.utc).isoformat(),
    }
