from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import unescape
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup


FACEBOOK_HOST_PATTERN = re.compile(r"(^|\.)facebook\.com$", re.IGNORECASE)
FACEBOOK_SHORT_HOSTS = {"fb.watch"}
POST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,40}$")
COUNT_UNIT_PATTERN = (
    r"(?:k|m|b|t|thousand|million|billion|trillion|\u4e07|\u842c|\u4ebf|\u5104|\u0e25\u0e49\u0e32\u0e19)"
)
SHARE_PATH_RE = re.compile(r"/share/(p|r|v)/([A-Za-z0-9_-]+)", re.IGNORECASE)


class FacebookErrorCode:
    INVALID_URL = "INVALID_URL"
    NOT_POST_URL = "NOT_POST_URL"
    NOT_FOUND = "NOT_FOUND"
    PARSE_FAILED = "PARSE_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL = "INTERNAL"


@dataclass
class FacebookExtractError(RuntimeError):
    code: str
    message: str
    status_code: int = 400
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.message


def extract_post_id_hint(url: str) -> str | None:
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return None

    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)

    for key in ("story_fbid", "fbid", "v"):
        value = (query.get(key) or [None])[0]
        if value and POST_ID_PATTERN.match(value):
            return value

    if host in FACEBOOK_SHORT_HOSTS and parts:
        value = parts[0]
        return value if POST_ID_PATTERN.match(value) else None

    if FACEBOOK_HOST_PATTERN.search(host):
        patterns = [
            r"/posts/([A-Za-z0-9_-]+)",
            r"/videos/([A-Za-z0-9_-]+)",
            r"/reel/([A-Za-z0-9_-]+)",
            r"/permalink/([A-Za-z0-9_-]+)",
            r"/share/p/([A-Za-z0-9_-]+)",
            r"/share/r/([A-Za-z0-9_-]+)",
            r"/share/v/([A-Za-z0-9_-]+)",
        ]
        for pattern in patterns:
            m = re.search(pattern, parsed.path, flags=re.IGNORECASE)
            if m and POST_ID_PATTERN.match(m.group(1)):
                return m.group(1)
        for part in reversed(parts):
            if POST_ID_PATTERN.match(part):
                return part

    return None


def _extract_author_hint(url: str) -> str | None:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if not FACEBOOK_HOST_PATTERN.search(host):
        return None

    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None

    first = parts[0].lstrip("@")
    reserved = {
        "reel",
        "watch",
        "video.php",
        "share",
        "groups",
        "events",
        "marketplace",
        "plugins",
        "login",
        "story.php",
        "photo.php",
    }
    if first.lower() in reserved:
        return None
    if re.fullmatch(r"\d+", first):
        return None
    return first or None


def _extract_author_from_mirror_text(text: str) -> tuple[str | None, str | None]:
    if not text:
        return None, None

    name_match = re.search(
        r"\[\*\*([^\]]+)\*\*\]\(https?://www\.facebook\.com/([A-Za-z0-9_.-]+)",
        text,
        flags=re.IGNORECASE,
    )
    if name_match:
        name = name_match.group(1).strip() or None
        handle = name_match.group(2).strip() or None
        return name, handle

    handle_match = re.search(
        r"https?://www\.facebook\.com/([A-Za-z0-9_.-]+)/videos/\d+",
        text,
        flags=re.IGNORECASE,
    )
    if handle_match:
        return None, (handle_match.group(1).strip() or None)

    return None, None


def _validate_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise FacebookExtractError(
            FacebookErrorCode.INVALID_URL,
            "Invalid URL. Please input a complete http/https Facebook post link.",
            status_code=400,
        )
    host = (parsed.hostname or "").lower()
    if not (FACEBOOK_HOST_PATTERN.search(host) or host in FACEBOOK_SHORT_HOSTS):
        raise FacebookExtractError(
            FacebookErrorCode.INVALID_URL,
            "Only facebook.com or fb.watch links are supported.",
            status_code=400,
        )
    normalized = parsed._replace(fragment="").geturl()
    share_kind, share_token = _extract_share_parts(normalized)
    if share_kind and share_token:
        return f"https://www.facebook.com/share/{share_kind}/{share_token}/"
    return normalized


def _headers() -> dict[str, str]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,th;q=0.8,zh-CN;q=0.7",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    cookie = (os.getenv("FACEBOOK_COOKIE") or "").strip()
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _cookie_pairs_from_env() -> list[tuple[str, str]]:
    raw = (os.getenv("FACEBOOK_COOKIE") or "").strip()
    if not raw:
        return []
    pairs: list[tuple[str, str]] = []
    for part in raw.split(";"):
        segment = part.strip()
        if not segment or "=" not in segment:
            continue
        name, value = segment.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            continue
        pairs.append((name, value))
    return pairs


def _extract_next_url_from_login_url(url: str) -> str | None:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if not FACEBOOK_HOST_PATTERN.search(host):
        return None
    if (parsed.path or "").lower() not in {"/login/", "/login.php"}:
        return None
    next_value = (parse_qs(parsed.query).get("next") or [None])[0]
    if not next_value:
        return None
    next_url = unquote(next_value)
    normalized = _normalize_candidate_url(next_url)
    if normalized:
        return normalized
    if next_url.startswith("/"):
        return _normalize_candidate_url(f"https://www.facebook.com{next_url}")
    return None


def _build_watch_fallback_urls(*urls: str) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    for raw in urls:
        try:
            parsed = urlparse((raw or "").strip())
        except Exception:
            continue
        host = (parsed.hostname or "").lower()
        if not FACEBOOK_HOST_PATTERN.search(host):
            continue

        path = (parsed.path or "").lower()
        if not any(token in path for token in ("/reel/", "/videos/", "/posts/", "/permalink/")):
            continue

        post_id = extract_post_id_hint(raw)
        if not post_id or not post_id.isdigit():
            continue

        watch_url = f"https://www.facebook.com/watch/?v={post_id}"
        if watch_url not in seen:
            seen.add(watch_url)
            candidates.append(watch_url)
    return candidates


def _extract_pfbid_parts(url: str) -> tuple[str | None, str | None]:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None, None
    host = (parsed.hostname or "").lower()
    if not FACEBOOK_HOST_PATTERN.search(host):
        return None, None
    parts = [p for p in (parsed.path or "").split("/") if p]
    if len(parts) < 3:
        return None, None
    if parts[1].lower() != "posts":
        return None, None
    post_token = (parts[2] or "").strip()
    if not post_token.lower().startswith("pfbid"):
        return None, None
    author = (parts[0] or "").strip().lstrip("@") or None
    return author, post_token


def _build_pfbid_fallback_urls(*urls: str) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        author, token = _extract_pfbid_parts(raw)
        if not token:
            continue
        base_path = f"/{author}/posts/{token}" if author else f"/posts/{token}"
        canonical = f"https://www.facebook.com{base_path}"
        variants = [
            canonical,
            f"https://m.facebook.com{base_path}",
            f"https://mbasic.facebook.com{base_path}",
            f"https://www.facebook.com/plugins/post.php?href={quote(canonical, safe='')}&show_text=true&width=500",
        ]
        if author:
            variants.extend(
                [
                    f"https://www.facebook.com/story.php?story_fbid={quote(token, safe='')}&id={quote(author, safe='')}",
                    f"https://m.facebook.com/story.php?story_fbid={quote(token, safe='')}&id={quote(author, safe='')}",
                    f"https://mbasic.facebook.com/story.php?story_fbid={quote(token, safe='')}&id={quote(author, safe='')}",
                    f"https://www.facebook.com/permalink.php?story_fbid={quote(token, safe='')}&id={quote(author, safe='')}",
                ]
            )
        for candidate in variants:
            key = candidate.strip().lower()
            if not key or key in seen:
                continue
            seen.add(key)
            candidates.append(candidate)
    return candidates


async def _fetch_html(url: str) -> tuple[str, str]:
    timeout = httpx.Timeout(30.0, connect=10.0)
    headers = _headers()
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        response = await client.get(url, headers=headers)
        if response.status_code < 400:
            response.encoding = "utf-8"
            return str(response.url), response.text

        # share links often return 400 with tracking params; retry without query first.
        if response.status_code in {400, 403, 429} and _is_share_url(url):
            parsed = urlparse(url)
            retry_url = parsed._replace(query="", fragment="").geturl()
            if retry_url != url:
                retry = await client.get(retry_url, headers=headers)
                if retry.status_code < 400:
                    retry.encoding = "utf-8"
                    return str(retry.url), retry.text

        if response.status_code in {400, 403, 429} and not _is_share_url(url):
            parsed = urlparse(url)
            retry_url = parsed._replace(query="", fragment="").geturl()
            if retry_url != url:
                try:
                    retry = await client.get(retry_url, headers=headers)
                    if retry.status_code < 400:
                        retry.encoding = "utf-8"
                        return str(retry.url), retry.text
                except Exception:
                    pass

        if response.status_code in {400, 403, 429}:
            fallback_urls = _build_watch_fallback_urls(url, str(response.url))
            fallback_urls.extend(_build_share_fallback_urls(url, str(response.url)))
            fallback_urls.extend(_build_pfbid_fallback_urls(url, str(response.url)))
            for fallback_url in fallback_urls:
                try:
                    retry = await client.get(fallback_url, headers=headers)
                except Exception:
                    continue
                if retry.status_code < 400:
                    retry.encoding = "utf-8"
                    return str(retry.url), retry.text
    # Final fallback: browser runtime can pass anti-bot/check pages better than plain HTTP.
    if response.status_code in {400, 403, 429}:
        parsed = urlparse(url)
        retry_url = parsed._replace(query="", fragment="").geturl()
        candidates = [url]
        if retry_url != url:
            candidates.append(retry_url)
        candidates.extend(_build_share_fallback_urls(url, str(response.url)))
        candidates.extend(_build_pfbid_fallback_urls(url, str(response.url)))
        for candidate in candidates:
            pw_result = await _fetch_html_playwright(candidate)
            if pw_result:
                return pw_result

    login_next = _extract_next_url_from_login_url(str(response.url))
    if login_next:
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
                response_next = await client.get(login_next, headers=headers)
            if response_next.status_code < 400:
                response_next.encoding = "utf-8"
                return str(response_next.url), response_next.text
        except Exception:
            pass

    raise FacebookExtractError(
        FacebookErrorCode.INTERNAL,
        f"Facebook returned HTTP {response.status_code}",
        status_code=502,
        details={"status_code": response.status_code, "resolved_url": str(response.url), "next_url": login_next},
    )


async def _fetch_html_playwright(url: str) -> tuple[str, str] | None:
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright
    except Exception:
        return None

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent=_headers()["User-Agent"],
                locale="en-US",
                extra_http_headers={
                    "Accept-Language": _headers()["Accept-Language"],
                    "Cache-Control": "no-cache",
                    "Pragma": "no-cache",
                },
            )
            cookie_pairs = _cookie_pairs_from_env()
            if cookie_pairs:
                cookies = []
                for name, value in cookie_pairs:
                    cookies.append({"name": name, "value": value, "domain": ".facebook.com", "path": "/"})
                    cookies.append({"name": name, "value": value, "domain": "www.facebook.com", "path": "/"})
                await context.add_cookies(cookies)
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(1800)
            html = await page.content()
            final_url = page.url
            await context.close()
            await browser.close()
            return final_url, html
    except (PlaywrightError, NotImplementedError, OSError):
        return None
    except Exception:
        return None


async def _resolve_share_target_from_redirects(url: str) -> str | None:
    timeout = httpx.Timeout(20.0, connect=8.0)
    headers = _headers()
    current = url
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=timeout) as client:
            for _ in range(6):
                response = await client.get(current, headers=headers)
                location = response.headers.get("location")
                if not location:
                    return current if _is_post_like_url(current) else None
                next_url = urljoin(current, location)
                if _is_post_like_url(next_url):
                    return next_url
                current = next_url
    except Exception:
        return None
    return current if _is_post_like_url(current) else None


def _is_share_url(url: str) -> bool:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if not FACEBOOK_HOST_PATTERN.search(host):
        return False
    parts = [p.lower() for p in parsed.path.split("/") if p]
    return bool(parts and parts[0] == "share")


def _extract_share_parts(url: str) -> tuple[str | None, str | None]:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None, None
    host = (parsed.hostname or "").lower()
    if not FACEBOOK_HOST_PATTERN.search(host):
        return None, None
    match = SHARE_PATH_RE.search(parsed.path or "")
    if not match:
        return None, None
    kind = (match.group(1) or "").lower()
    token = (match.group(2) or "").strip()
    if not kind or not token:
        return None, None
    return kind, token


def _build_share_fallback_urls(*urls: str) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        kind, token = _extract_share_parts(raw)
        if not (kind and token):
            continue
        variants = [
            f"https://www.facebook.com/share/{kind}/{token}/",
            f"https://m.facebook.com/share/{kind}/{token}/",
            f"https://mbasic.facebook.com/share/{kind}/{token}/",
        ]
        for candidate in variants:
            key = candidate.strip().lower()
            if not key or key in seen:
                continue
            seen.add(key)
            candidates.append(candidate)
    return candidates


def _is_post_like_url(url: str) -> bool:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if not FACEBOOK_HOST_PATTERN.search(host):
        return False
    path = parsed.path.lower()
    if path == "/watch":
        query = parse_qs(parsed.query)
        v = (query.get("v") or [None])[0]
        return bool(v and POST_ID_PATTERN.match(v))
    patterns = (
        r"/reel/([A-Za-z0-9_-]+)",
        r"/videos/([A-Za-z0-9_-]+)",
        r"/posts/([A-Za-z0-9_-]+)",
        r"/permalink/([A-Za-z0-9_-]+)",
    )
    return any(re.search(pattern, path, flags=re.IGNORECASE) for pattern in patterns)


def _normalize_candidate_url(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    text = text.replace("\\/", "/")
    text = unescape(text)
    text = text.strip("\"' ")
    if text.startswith("//"):
        text = f"https:{text}"
    elif text.startswith("/watch/"):
        text = f"https://www.facebook.com{text}"
    elif text.startswith("watch/"):
        text = f"https://www.facebook.com/{text}"
    if "facebook.com/l.php?" in text and "u=" in text:
        try:
            query = parse_qs(urlparse(text).query)
            inner = (query.get("u") or [None])[0]
            if inner:
                text = unquote(inner)
        except Exception:
            pass
    if not text.startswith(("http://", "https://")):
        return None
    try:
        parsed = urlparse(text)
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if not FACEBOOK_HOST_PATTERN.search(host):
        return None
    return text


def _extract_post_candidates_from_text(text: str) -> list[str]:
    if not text:
        return []
    patterns = (
        r'https?://(?:www\.)?facebook\.com/watch/\?[^"\'<>\s]+',
        r'https?:\\/\\/(?:www\\.)?facebook\\.com\\/watch\\/\\?[^"\'<>\s]+',
        r'https?://(?:www\.)?facebook\.com/(?:reel|videos|posts|permalink)/[^"\'<>\s]+',
        r'https?:\\/\\/(?:www\\.)?facebook\\.com\\/(?:reel|videos|posts|permalink)\\/[^"\'<>\s]+',
        r'https?://(?:www\.)?facebook\.com/share/(?:p|r|v)/[^"\'<>\s]+',
        r'https?:\\/\\/(?:www\\.)?facebook\\.com\\/share\\/(?:p|r|v)\\/[^"\'<>\s]+',
        r'(/watch/\?[^"\'<>\s]+)',
        r'(/(?:reel|videos|posts|permalink)/[^"\'<>\s]+)',
        r'(/share/(?:p|r|v)/[^"\'<>\s]+)',
        r'https%3A%2F%2F(?:www%2E)?facebook%2Ecom%2Fwatch%2F%3F[^"\'<>\s]+',
        r'https%3A%2F%2F(?:www%2E)?facebook%2Ecom%2F(?:reel|videos|posts|permalink)%2F[^"\'<>\s]+',
        r'https%3A%2F%2F(?:www%2E)?facebook%2Ecom%2Fshare%2F(?:p|r|v)%2F[^"\'<>\s]+',
    )
    candidates: list[str] = []
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            candidate = _normalize_candidate_url(match.group(1) if match.groups() else match.group(0))
            if candidate:
                candidates.append(candidate)
    seen: set[str] = set()
    result: list[str] = []
    for item in candidates:
        key = item.strip()
        if key and key not in seen:
            seen.add(key)
            result.append(key)
        if len(result) >= 5:
            break
    return result


def _extract_facebook_profile_refs_from_html(html: str) -> tuple[str | None, str | None]:
    if not html:
        return None, None

    owner_as_page_id = None
    owner_user_id = None

    owner_as_page = re.search(
        r'"owner_as_page"\s*:\s*\{.{0,260}?"id":"(\d{5,20})"',
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if owner_as_page:
        owner_as_page_id = owner_as_page.group(1)

    owner_user = re.search(
        r'"owner"\s*:\s*\{.{0,260}?"id":"(\d{5,20})"',
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if owner_user:
        owner_user_id = owner_user.group(1)

    page_id_prop = re.search(r'"pageID"\s*:\s*"(\d{5,20})"', html, flags=re.IGNORECASE)
    if page_id_prop and not owner_user_id:
        owner_user_id = page_id_prop.group(1)

    return owner_as_page_id, owner_user_id


async def _fetch_facebook_page_plugin_html(page_ref: str) -> str | None:
    token = (page_ref or "").strip().strip("/")
    if not token:
        return None

    page_url = f"https://www.facebook.com/{token}"
    plugin_url = (
        "https://www.facebook.com/plugins/page.php"
        f"?href={quote(page_url, safe='')}"
        "&tabs=timeline"
        "&width=500"
        "&height=700"
        "&small_header=false"
        "&adapt_container_width=true"
        "&hide_cover=false"
        "&show_facepile=true"
        "&appId="
    )
    timeout = httpx.Timeout(20.0, connect=8.0)
    headers = {"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.9"}
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            response = await client.get(plugin_url, headers=headers)
    except Exception:
        return None
    if response.status_code != 200:
        return None
    response.encoding = "utf-8"
    return response.text


def _extract_facebook_followers_from_plugin_html(html: str) -> int | None:
    if not html:
        return None
    patterns = (
        r">\s*([0-9][0-9,.\sKMBTkmbt]+)\s+followers\s*<",
        r"\*\*([0-9][0-9,.\sKMBTkmbt]+)\*\*\s+followers",
    )
    for pattern in patterns:
        m = re.search(pattern, html, flags=re.IGNORECASE)
        if not m:
            continue
        value = _to_count_int(m.group(1))
        if value is not None:
            return value
    return None


def _extract_facebook_page_id_from_plugin_html(html: str) -> str | None:
    if not html:
        return None
    patterns = (
        r'"pageID"\s*:\s*"(\d{5,20})"',
        r'https?://www\.facebook\.com/(\d{5,20})\?ref=embed_page',
    )
    for pattern in patterns:
        m = re.search(pattern, html, flags=re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def _extract_facebook_visible_posts_from_mirror_text(text: str) -> int | None:
    if not text:
        return None
    pattern = (
        r"https?://www\.facebook\.com/"
        r"(?:"
        r"(?:[A-Za-z0-9_.-]+/(?:videos|posts|reel|permalink)/[A-Za-z0-9_.%-]+)"
        r"|(?:reel/[A-Za-z0-9_.%-]+)"
        r"|(?:watch/\?v=[A-Za-z0-9_.%-]+)"
        r")"
    )
    ids: set[str] = set()
    for m in re.finditer(pattern, text, flags=re.IGNORECASE):
        candidate = (m.group(0) or "").strip().rstrip(").,;]")
        post_id = extract_post_id_hint(candidate)
        if post_id:
            ids.add(post_id)
    return len(ids) if ids else None


async def _enrich_facebook_page_profile(
    page_ref: str | None,
) -> tuple[str | None, int | None, int | None]:
    token = (page_ref or "").strip().strip("/")
    if not token:
        return None, None, None

    page_id = None
    followers = None
    posts = None

    plugin_html = await _fetch_facebook_page_plugin_html(token)
    if plugin_html:
        page_id = _extract_facebook_page_id_from_plugin_html(plugin_html)
        followers = _extract_facebook_followers_from_plugin_html(plugin_html)

    mirror_url = f"https://www.facebook.com/{token}/about"
    mirror_text = await _fetch_mirror_text(mirror_url)
    if mirror_text:
        if followers is None:
            followers = _extract_facebook_followers_from_plugin_html(mirror_text)
        posts = _extract_facebook_visible_posts_from_mirror_text(mirror_text)

    if posts is None:
        mirror_videos = await _fetch_mirror_text(f"https://www.facebook.com/{token}/videos")
        if mirror_videos:
            posts = _extract_facebook_visible_posts_from_mirror_text(mirror_videos)

    return page_id, followers, posts


async def _follow_share_to_post(
    validated_url: str,
    resolved_url: str,
    html: str,
) -> tuple[str, str, bool]:
    if not (_is_share_url(validated_url) or _is_share_url(resolved_url)):
        return resolved_url, html, False
    if _is_post_like_url(resolved_url):
        return resolved_url, html, False

    candidates = []
    for source_url in (validated_url, resolved_url):
        target = await _resolve_share_target_from_redirects(source_url)
        if target:
            candidates.append(target)
    candidates.extend(_extract_post_candidates_from_text(html))
    for source_url in (resolved_url, validated_url):
        mirror_text = await _fetch_mirror_text(source_url)
        if mirror_text:
            candidates.extend(_extract_post_candidates_from_text(mirror_text))
    resolved_post_id = extract_post_id_hint(resolved_url)
    if resolved_post_id and resolved_post_id.isdigit():
        candidates.append(f"https://www.facebook.com/watch/?v={resolved_post_id}")

    seen: set[str] = set()
    for candidate in candidates:
        key = candidate.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            hop_url, hop_html = await _fetch_html(candidate)
        except Exception:
            continue
        if _is_post_like_url(hop_url) or _is_post_like_url(candidate):
            return hop_url, hop_html, True

    for source_url in (resolved_url, validated_url):
        pw = await _fetch_html_playwright(source_url)
        if not pw:
            continue
        pw_url, pw_html = pw
        if _is_post_like_url(pw_url):
            return pw_url, pw_html, True
        pw_candidates = _extract_post_candidates_from_text(pw_html)
        for candidate in pw_candidates:
            try:
                hop_url, hop_html = await _fetch_html(candidate)
            except Exception:
                continue
            if _is_post_like_url(hop_url) or _is_post_like_url(candidate):
                return hop_url, hop_html, True
    return resolved_url, html, False


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    digits = re.sub(r"[^\d]", "", text)
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def _parse_number_token(token: str) -> float | None:
    text = (token or "").strip().replace(" ", "")
    if not text:
        return None
    if "," in text and "." in text:
        text = text.replace(",", "")
    elif "," in text:
        head, tail = text.rsplit(",", 1)
        text = f"{head}.{tail}" if len(tail) <= 2 else text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def _to_count_int(text: Any) -> int | None:
    if text is None:
        return None
    raw = str(text).strip().replace("\xa0", " ").replace("\u202f", " ")
    if not raw:
        return None

    compact = re.search(rf"(\d+(?:[.,]\d+)?)\s*({COUNT_UNIT_PATTERN})\b", raw, flags=re.IGNORECASE)
    if compact:
        base = _parse_number_token(compact.group(1)) or 0.0
        unit = compact.group(2).lower()
        multiplier = {
            "k": 1_000,
            "m": 1_000_000,
            "b": 1_000_000_000,
            "t": 1_000_000_000_000,
            "thousand": 1_000,
            "million": 1_000_000,
            "billion": 1_000_000_000,
            "trillion": 1_000_000_000_000,
            "\u4e07": 10_000,
            "\u842c": 10_000,
            "\u4ebf": 100_000_000,
            "\u5104": 100_000_000,
            "\u0e25\u0e49\u0e32\u0e19": 1_000_000,
        }.get(unit, 1)
        if base > 0:
            return int(base * multiplier)
    return _to_int(raw)


def _normalize_published_iso(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if re.fullmatch(r"\d{10,13}", text):
        try:
            ts = int(text)
            if len(text) == 13:
                ts = ts / 1000
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            return dt.isoformat()
        except (ValueError, OverflowError):
            return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        return f"{text}T00:00:00+00:00"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def _extract_json_ld_items(soup: BeautifulSoup) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for node in soup.find_all("script", attrs={"type": "application/ld+json"}):
        text = node.string or node.text or ""
        if not text.strip():
            continue
        try:
            data = json.loads(text)
        except Exception:
            continue
        if isinstance(data, list):
            items.extend([p for p in data if isinstance(p, dict)])
        elif isinstance(data, dict):
            graph = data.get("@graph")
            if isinstance(graph, list):
                items.extend([p for p in graph if isinstance(p, dict)])
            items.append(data)
    return items


def _pick_post_json_ld(items: list[dict[str, Any]]) -> dict[str, Any]:
    for item in items:
        t = item.get("@type")
        joined = " ".join(str(x) for x in t) if isinstance(t, list) else str(t or "")
        low = joined.lower()
        if any(k in low for k in ("socialmediaposting", "videoobject", "article")):
            return item
    return {}


def _extract_stat_from_html(html: str, keys: tuple[str, ...]) -> int | None:
    for key in keys:
        m = re.search(rf'"{re.escape(key)}"\s*:\s*("?)([\d.,]+)\1', html)
        if not m:
            continue
        value = _to_count_int(m.group(2))
        if value is not None:
            return value
    return None


def _extract_count_from_text(text: str, keywords: tuple[str, ...]) -> int | None:
    if not text:
        return None
    escaped = "|".join(re.escape(k) for k in keywords)
    number = rf"\d+(?:[.,]\d+)?(?:\s*{COUNT_UNIT_PATTERN})?"
    patterns = [
        rf"({number})\s*(?:\u4e2a|\u500b|\u6b21|\u6761|\u689d|\u5247|\u0e04\u0e23\u0e31\u0e49\u0e07)?\s*(?:{escaped})",
        rf"(?:{escaped})\s*[:\uff1a]?\s*({number})",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, flags=re.IGNORECASE)
        if not m:
            continue
        value = _to_count_int(m.group(1))
        if value is not None:
            return value
    return None


def _extract_stats_from_texts(*texts: str) -> dict[str, int | None]:
    view_keys = ("views", "view", "\u64ad\u653e", "\u6b21\u64ad\u653e", "\u89c2\u770b", "\u0e23\u0e31\u0e1a\u0e0a\u0e21")
    like_keys = ("reactions", "reaction", "likes", "like", "\u5fc3\u60c5", "\u0e16\u0e39\u0e01\u0e43\u0e08")
    comment_keys = ("comments", "comment", "\u8bc4\u8bba", "\u0e04\u0e27\u0e32\u0e21\u0e04\u0e34\u0e14\u0e40\u0e2b\u0e47\u0e19")
    share_keys = ("shares", "share", "\u5206\u4eab", "\u0e41\u0e0a\u0e23\u0e4c")
    result: dict[str, int | None] = {"views": None, "likes": None, "comments": None, "shares": None}
    for text in texts:
        if not text:
            continue
        if result["views"] is None:
            result["views"] = _extract_count_from_text(text, view_keys)
        if result["likes"] is None:
            result["likes"] = _extract_count_from_text(text, like_keys)
        if result["comments"] is None:
            result["comments"] = _extract_count_from_text(text, comment_keys)
        if result["shares"] is None:
            result["shares"] = _extract_count_from_text(text, share_keys)
    return result


def _extract_count_near_post_id(
    html: str,
    post_id: str | None,
    keys: tuple[str, ...],
    max_chars: int = 8000,
) -> int | None:
    if not html or not post_id or not keys:
        return None
    pid = re.escape(post_id)
    key_group = "|".join(re.escape(key) for key in keys)
    value_pattern = rf'([0-9][0-9., ]{{0,20}}(?:\s*{COUNT_UNIT_PATTERN})?)'
    patterns = (
        rf"{pid}.{{0,{max_chars}}}?\"(?:{key_group})\"\s*:\s*\"?{value_pattern}\"?",
        rf"\"(?:{key_group})\"\s*:\s*\"?{value_pattern}\"?.{{0,{max_chars}}}?{pid}",
    )
    candidates: list[tuple[int, int]] = []
    for pattern in patterns:
        for match in re.finditer(pattern, html, flags=re.IGNORECASE | re.DOTALL):
            value = _to_count_int(match.group(1))
            if value is None:
                continue
            span = match.end() - match.start()
            candidates.append((span, value))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _extract_published_raw_near_post_id(
    html: str,
    post_id: str | None,
    max_chars: int = 12000,
) -> str | None:
    if not html or not post_id:
        return None
    pid = re.escape(post_id)
    keys = (
        "article_published_time",
        "publish_time",
        "published_time",
        "publishTime",
        "created_time",
        "creation_time",
        "creation_timestamp",
        "datePublished",
        "uploadDate",
    )
    key_group = "|".join(re.escape(key) for key in keys)
    value_pattern = r'([^",}\]]{3,40})'
    patterns = (
        rf"{pid}.{{0,{max_chars}}}?\"(?:{key_group})\"\s*:\s*\"?{value_pattern}\"?",
        rf"\"(?:{key_group})\"\s*:\s*\"?{value_pattern}\"?.{{0,{max_chars}}}?{pid}",
    )
    candidates: list[tuple[int, str]] = []
    for pattern in patterns:
        for match in re.finditer(pattern, html, flags=re.IGNORECASE | re.DOTALL):
            raw = (match.group(1) or "").strip()
            if not raw:
                continue
            span = match.end() - match.start()
            candidates.append((span, raw))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _clean_fb_title(raw_title: str) -> str:
    text = (raw_title or "").strip()
    if not text:
        return ""
    parts = [p.strip() for p in text.split("|")]
    if len(parts) >= 2 and _looks_like_metric_text(parts[0]):
        cleaned = " | ".join(parts[1:]).strip()
        return cleaned or text
    return text


def _looks_like_metric_text(text: str) -> bool:
    normalized = (text or "").strip().lower()
    if not normalized:
        return False
    metric_keywords = (
        "view",
        "views",
        "reaction",
        "reactions",
        "like",
        "likes",
        "comment",
        "comments",
        "share",
        "shares",
        "\u64ad\u653e",
        "\u89c2\u770b",
        "\u5fc3\u60c5",
        "\u8bc4\u8bba",
        "\u5206\u4eab",
        "\u0e23\u0e31\u0e1a\u0e0a\u0e21",
        "\u0e16\u0e39\u0e01\u0e43\u0e08",
        "\u0e04\u0e27\u0e32\u0e21\u0e04\u0e34\u0e14\u0e40\u0e2b\u0e47\u0e19",
        "\u0e41\u0e0a\u0e23\u0e4c",
        "\u1000\u103c\u100a\u1037\u103a\u101b\u103e\u102f\u1019\u103e\u102f",
        "\u1010\u102f\u1036\u1037\u1015\u103c\u1014\u103a\u1019\u103e\u102f",
    )
    if any(keyword in normalized for keyword in metric_keywords):
        return True
    if "\u00b7" in normalized and len(re.findall(r"\d", normalized)) >= 2:
        return True
    return False


def _extract_mirror_title(text: str) -> str | None:
    if not text:
        return None
    match = re.search(r"(?im)^Title:\s*(.+)$", text)
    if not match:
        return None
    title = (match.group(1) or "").strip()
    return title or None


def _extract_author_from_title(text: str) -> str | None:
    title = (text or "").strip()
    if not title or "|" not in title:
        return None
    parts = [p.strip() for p in title.split("|") if p.strip()]
    if len(parts) < 2:
        return None
    candidate = parts[-1]
    if len(candidate) > 80:
        return None
    if "http://" in candidate or "https://" in candidate:
        return None
    if _looks_like_metric_text(candidate):
        return None
    return candidate


def _strip_author_suffix_from_title(text: str) -> str:
    title = (text or "").strip()
    if not title or "|" not in title:
        return title
    author = _extract_author_from_title(title)
    if not author:
        return title
    parts = [p.strip() for p in title.split("|") if p.strip()]
    cleaned = " | ".join(parts[:-1]).strip()
    return cleaned or title


def _looks_like_login_wall(text: str) -> bool:
    lowered = (text or "").lower()
    if not lowered:
        return False
    markers = (
        "log into facebook",
        "log in",
        "forgot password",
        "create new account",
        "/login/",
    )
    hit = sum(1 for marker in markers if marker in lowered)
    return hit >= 2


async def _fetch_mirror_text(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return None
    if not FACEBOOK_HOST_PATTERN.search((parsed.hostname or "").lower()):
        return None
    mirror_url = f"https://r.jina.ai/http://{url.split('://', 1)[1]}"
    timeout = httpx.Timeout(10.0, connect=5.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(mirror_url, headers=_headers())
    except Exception:
        return None
    if response.status_code != 200:
        return None
    response.encoding = "utf-8"
    text = response.text or ""
    return text if text.strip() else None


def _mirror_candidates(validated_url: str, resolved_url: str, post_id: str | None) -> list[str]:
    candidates = [resolved_url, validated_url]
    if post_id and post_id.isdigit():
        candidates.append(f"https://www.facebook.com/watch/?v={post_id}")
    uniq: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        key = item.strip()
        if key and key not in seen:
            seen.add(key)
            uniq.append(key)
    return uniq


def _quality_score(
    post_id: str | None,
    title: str | None,
    description: str | None,
    cover: str | None,
    author_name: str | None,
    views: int | None,
    likes: int | None,
    comments: int | None,
    shares: int | None,
) -> int:
    score = 0
    if post_id:
        score += 1
    normalized_title = (title or "").strip().lower()
    if normalized_title and normalized_title not in {"facebook", "log into facebook"}:
        score += 2
    if description:
        score += 2
    if author_name:
        score += 1
    if cover:
        score += 1
    if any(value is not None for value in (views, likes, comments, shares)):
        score += 2
    return score


async def extract_public_post(url: str) -> dict[str, Any]:
    validated_url = _validate_url(url)
    resolved_url, html = await _fetch_html(validated_url)
    resolved_url, html, followed_post_hop = await _follow_share_to_post(validated_url, resolved_url, html)
    soup = BeautifulSoup(html, "html.parser")

    raw_title = (
        (soup.find("meta", attrs={"property": "og:title"}) or {}).get("content")
        or (soup.find("meta", attrs={"name": "title"}) or {}).get("content")
        or ""
    )
    title = _clean_fb_title(raw_title)
    description = (
        (soup.find("meta", attrs={"property": "og:description"}) or {}).get("content")
        or (soup.find("meta", attrs={"name": "description"}) or {}).get("content")
        or ""
    )
    cover = ((soup.find("meta", attrs={"property": "og:image"}) or {}).get("content") or "").strip()
    video_url = ((soup.find("meta", attrs={"property": "og:video"}) or {}).get("content") or "").strip()
    published_raw = ((soup.find("meta", attrs={"property": "article:published_time"}) or {}).get("content") or "").strip()

    json_ld_items = _extract_json_ld_items(soup)
    post_ld = _pick_post_json_ld(json_ld_items)
    if not title:
        title = str(post_ld.get("name") or post_ld.get("headline") or "").strip()
    if title:
        title = _strip_author_suffix_from_title(title)
    if title and _looks_like_metric_text(title):
        title = ""
    if not description:
        description = str(post_ld.get("description") or post_ld.get("articleBody") or "").strip()
    if not cover:
        cover = str(post_ld.get("thumbnailUrl") or post_ld.get("image") or "").strip()
    if not video_url:
        video_url = str(post_ld.get("contentUrl") or "").strip()
    if not published_raw:
        published_raw = str(post_ld.get("datePublished") or post_ld.get("uploadDate") or "").strip()

    input_post_id = extract_post_id_hint(validated_url)
    resolved_post_id = extract_post_id_hint(resolved_url)
    post_id = resolved_post_id or input_post_id
    if not post_id:
        m = re.search(r'"post_id"\s*:\s*"([A-Za-z0-9_-]{6,40})"', html)
        if m:
            post_id = m.group(1)

    raw_author = post_ld.get("author")
    author = raw_author if isinstance(raw_author, dict) else (raw_author[0] if isinstance(raw_author, list) and raw_author and isinstance(raw_author[0], dict) else {})
    author_name = str(author.get("name") or "").strip() or None
    author_url = str(author.get("url") or author.get("@id") or "").strip() or None
    author_id = extract_post_id_hint(author_url) if author_url else None
    author_followers = None
    author_posts = None
    author_hint = _extract_author_hint(resolved_url) or _extract_author_hint(validated_url)
    author_from_title = _extract_author_from_title(raw_title) or _extract_author_from_title(title)
    if not author_name and author_from_title:
        author_name = author_from_title
    if not author_name and author_hint:
        author_name = author_hint
    if not author_url and author_hint:
        author_url = f"https://www.facebook.com/{author_hint}/"
    if author_url and author_url.rstrip("/").endswith("/people"):
        author_url = None

    owner_as_page_id, owner_user_id = _extract_facebook_profile_refs_from_html(html)
    if not author_id and owner_as_page_id:
        author_id = owner_as_page_id
    if not author_id and owner_user_id:
        author_id = owner_user_id

    profile_candidates: list[str] = []
    seen_profile: set[str] = set()
    for candidate in (author_hint, _extract_author_hint(author_url or ""), owner_as_page_id, author_id):
        token = (candidate or "").strip().strip("/")
        if not token:
            continue
        if token in seen_profile:
            continue
        seen_profile.add(token)
        profile_candidates.append(token)

    for token in profile_candidates:
        page_id_enriched, followers_enriched, posts_enriched = await _enrich_facebook_page_profile(token)
        if not author_id and page_id_enriched:
            author_id = page_id_enriched
        if author_followers is None and followers_enriched is not None:
            author_followers = followers_enriched
        if author_posts is None and posts_enriched is not None:
            author_posts = posts_enriched
        if author_id and author_followers is not None and author_posts is not None:
            break

    like_html_keys = ("reaction_count", "reactioncount", "like_count", "reactionCount")
    comment_html_keys = ("comment_count", "commentcount", "commentCount", "comments_count")
    share_html_keys = ("share_count", "sharecount", "shareCount", "shares_count")
    view_html_keys = ("play_count", "view_count", "video_view_count", "viewCount", "videoPlayCount")

    like_near_keys = like_html_keys + ("feedback_reaction_count",)
    comment_near_keys = comment_html_keys + ("total_comment_count", "feedback_comment_count")
    share_near_keys = share_html_keys + ("share_count_reduced",)
    view_near_keys = view_html_keys + ("video_play_count", "playCount")

    likes = _extract_stat_from_html(html, like_html_keys)
    comments = _extract_stat_from_html(html, comment_html_keys)
    shares = _extract_stat_from_html(html, share_html_keys)
    views = _extract_stat_from_html(html, view_html_keys)

    if views is None:
        views = _extract_count_near_post_id(html, post_id, view_near_keys)
    if likes is None:
        likes = _extract_count_near_post_id(html, post_id, like_near_keys)
    if comments is None:
        comments = _extract_count_near_post_id(html, post_id, comment_near_keys)
    if shares is None:
        shares = _extract_count_near_post_id(html, post_id, share_near_keys)
    if not published_raw:
        published_raw = _extract_published_raw_near_post_id(html, post_id)

    full_text = soup.get_text(" ", strip=True)
    text_stats = _extract_stats_from_texts(raw_title, description, full_text[:6000])
    if views is None:
        views = text_stats["views"]
    if likes is None:
        likes = text_stats["likes"]
    if comments is None:
        comments = text_stats["comments"]
    if shares is None:
        shares = text_stats["shares"]

    mirror_used = False
    if any(value is None for value in (views, likes, comments, shares)) or not author_name or not title:
        mirror_post_id = resolved_post_id or post_id
        for candidate in _mirror_candidates(validated_url, resolved_url, mirror_post_id):
            mirror_text = await _fetch_mirror_text(candidate)
            if not mirror_text:
                continue
            mirror_stats = _extract_stats_from_texts(mirror_text)
            if views is None and mirror_stats["views"] is not None:
                views = mirror_stats["views"]
                mirror_used = True
            if likes is None and mirror_stats["likes"] is not None:
                likes = mirror_stats["likes"]
                mirror_used = True
            if comments is None and mirror_stats["comments"] is not None:
                comments = mirror_stats["comments"]
                mirror_used = True
            if shares is None and mirror_stats["shares"] is not None:
                shares = mirror_stats["shares"]
                mirror_used = True
            if not author_name or not author_url:
                mirror_author_name, mirror_author_handle = _extract_author_from_mirror_text(mirror_text)
                if not author_name and mirror_author_name:
                    author_name = mirror_author_name
                    mirror_used = True
                if not author_url and mirror_author_handle:
                    author_url = f"https://www.facebook.com/{mirror_author_handle}/"
                    mirror_used = True
            mirror_title = _extract_mirror_title(mirror_text)
            if mirror_title:
                cleaned_mirror_title = _strip_author_suffix_from_title(_clean_fb_title(mirror_title))
                mirror_author_from_title = _extract_author_from_title(mirror_title)
                if mirror_author_from_title and not author_name:
                    author_name = mirror_author_from_title
                    mirror_used = True
                if cleaned_mirror_title and (not title or _looks_like_metric_text(title)):
                    title = cleaned_mirror_title
                    mirror_used = True
            if comments is not None and shares is not None and author_name and title:
                break

    pw_enriched = False
    if comments is None or shares is None or not published_raw:
        for source_url in (resolved_url, validated_url):
            pw_result = await _fetch_html_playwright(source_url)
            if not pw_result:
                continue
            pw_url, pw_html = pw_result
            pw_soup = BeautifulSoup(pw_html, "html.parser")
            pw_full_text = pw_soup.get_text(" ", strip=True)
            pw_stats = _extract_stats_from_texts(pw_full_text[:12000])

            if views is None:
                candidate = _extract_stat_from_html(pw_html, view_html_keys)
                if candidate is None:
                    candidate = _extract_count_near_post_id(pw_html, post_id, view_near_keys)
                if candidate is None:
                    candidate = pw_stats["views"]
                if candidate is not None:
                    views = candidate
                    pw_enriched = True

            if likes is None:
                candidate = _extract_stat_from_html(pw_html, like_html_keys)
                if candidate is None:
                    candidate = _extract_count_near_post_id(pw_html, post_id, like_near_keys)
                if candidate is None:
                    candidate = pw_stats["likes"]
                if candidate is not None:
                    likes = candidate
                    pw_enriched = True

            if comments is None:
                candidate = _extract_stat_from_html(pw_html, comment_html_keys)
                if candidate is None:
                    candidate = _extract_count_near_post_id(pw_html, post_id, comment_near_keys)
                if candidate is None:
                    candidate = pw_stats["comments"]
                if candidate is not None:
                    comments = candidate
                    pw_enriched = True

            if shares is None:
                candidate = _extract_stat_from_html(pw_html, share_html_keys)
                if candidate is None:
                    candidate = _extract_count_near_post_id(pw_html, post_id, share_near_keys)
                if candidate is None:
                    candidate = pw_stats["shares"]
                if candidate is not None:
                    shares = candidate
                    pw_enriched = True

            if not published_raw:
                pw_published_raw = ((pw_soup.find("meta", attrs={"property": "article:published_time"}) or {}).get("content") or "").strip()
                if not pw_published_raw:
                    pw_post_ld = _pick_post_json_ld(_extract_json_ld_items(pw_soup))
                    pw_published_raw = str(pw_post_ld.get("datePublished") or pw_post_ld.get("uploadDate") or "").strip()
                if not pw_published_raw:
                    pw_published_raw = _extract_published_raw_near_post_id(pw_html, post_id)
                if pw_published_raw:
                    published_raw = pw_published_raw
                    pw_enriched = True

            if not resolved_url and pw_url:
                resolved_url = pw_url

            if comments is not None and shares is not None and published_raw:
                break

    if not title and description:
        title = description.strip()
    if (title or "").strip().lower() in {"facebook", "log into facebook"} and not description:
        title = ""

    login_next = _extract_next_url_from_login_url(resolved_url)
    resolved_path = (urlparse((resolved_url or "").strip()).path or "").lower()
    resolved_is_login = resolved_path in {"/login/", "/login.php"}
    if resolved_is_login or login_next or _looks_like_login_wall(html):
        error_message = "Facebook returned a login wall/private page. Public fields are unavailable for this URL."
        if login_next:
            error_message += f" Final target: {login_next}"
        if not _cookie_pairs_from_env():
            error_message += " Set FACEBOOK_COOKIE to scrape login-required posts."
        raise FacebookExtractError(
            FacebookErrorCode.PARSE_FAILED,
            error_message,
            status_code=502,
            details={
                "login_wall": True,
                "resolved_url": resolved_url,
                "next_url": login_next,
            },
        )

    has_any_metric = any(value is not None for value in (views, likes, comments, shares))
    if _is_share_url(validated_url) and not has_any_metric and not _is_post_like_url(resolved_url):
        raise FacebookExtractError(
            FacebookErrorCode.PARSE_FAILED,
            "Facebook share URL resolved but public metrics are unavailable. Please use the final watch/reel/posts/video URL.",
            status_code=502,
            details={"resolved_url": resolved_url},
        )

    published_iso = _normalize_published_iso(published_raw)
    quality = _quality_score(post_id, title, description, cover, author_name, views, likes, comments, shares)
    if quality < 4:
        error_message = "Unable to parse enough public fields from this Facebook URL."
        if _looks_like_login_wall(html):
            error_message = "Facebook returned a login wall/private page. Public fields are unavailable for this URL."
            if login_next:
                error_message += f" Final target: {login_next}"
            if not _cookie_pairs_from_env():
                error_message += " Set FACEBOOK_COOKIE to scrape login-required posts."
        elif _is_share_url(validated_url) or _is_share_url(resolved_url):
            error_message = "Facebook share URL is hard to parse. Please use the final watch/reel/posts/video URL."
        raise FacebookExtractError(
            FacebookErrorCode.PARSE_FAILED,
            error_message,
            status_code=502,
            details={
                "quality_score": quality,
                "login_wall": _looks_like_login_wall(html),
                "resolved_url": resolved_url,
                "next_url": login_next,
            },
        )

    source_script = "og/meta+jsonld"
    if mirror_used:
        source_script += "+mirror"
    if pw_enriched:
        source_script += "+pw"

    fetch_method = "httpx+share-hop" if followed_post_hop else "httpx"
    if pw_enriched:
        fetch_method += "+pw-enrich"

    return {
        "platform": "facebook",
        "input_url": validated_url,
        "resolved_url": resolved_url,
        "post_id": post_id,
        "title": title or None,
        "description": description or None,
        "published_time_iso_utc": published_iso,
        "published_time_raw": published_raw or None,
        "stats": {
            "views": views,
            "likes": likes,
            "comments": comments,
            "shares": shares,
        },
        "author": {
            "id": author_id,
            "name": author_name,
            "url": author_url,
            "followers": author_followers,
            "posts": author_posts,
        },
        "media": {
            "cover": cover or None,
            "video_url": video_url or None,
        },
        "source_script": source_script,
        "fetch_method": fetch_method,
        "quality_score": quality,
        "extracted_at_utc": datetime.now(tz=timezone.utc).isoformat(),
    }
