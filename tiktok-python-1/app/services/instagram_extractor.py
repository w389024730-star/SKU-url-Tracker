from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from bs4 import BeautifulSoup


INSTAGRAM_HOST_PATTERN = re.compile(r"(^|\.)instagram\.com$", re.IGNORECASE)
SHORTCODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{5,20}$")


class InstagramErrorCode:
    INVALID_URL = "INVALID_URL"
    NOT_POST_URL = "NOT_POST_URL"
    NOT_FOUND = "NOT_FOUND"
    PARSE_FAILED = "PARSE_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL = "INTERNAL"


@dataclass
class InstagramExtractError(RuntimeError):
    code: str
    message: str
    status_code: int = 400
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.message


def extract_shortcode_hint(url: str) -> str | None:
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return None

    host = (parsed.hostname or "").lower()
    if not INSTAGRAM_HOST_PATTERN.search(host):
        return None

    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0].lower() in {"p", "reel", "tv"}:
        code = parts[1].strip()
        if SHORTCODE_PATTERN.match(code):
            return code
    return None


def _extract_author_hint(url: str) -> str | None:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if not INSTAGRAM_HOST_PATTERN.search(host):
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None
    first = parts[0].strip().lstrip("@")
    reserved = {"p", "reel", "tv", "stories", "explore", "accounts", "reels"}
    if first.lower() in reserved:
        return None
    return first or None


def _validate_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise InstagramExtractError(
            InstagramErrorCode.INVALID_URL,
            "Invalid URL. Please input a complete http/https Instagram post link.",
            status_code=400,
        )

    host = (parsed.hostname or "").lower()
    if not INSTAGRAM_HOST_PATTERN.search(host):
        raise InstagramExtractError(
            InstagramErrorCode.INVALID_URL,
            "Only instagram.com links are supported.",
            status_code=400,
        )

    if not extract_shortcode_hint(cleaned):
        raise InstagramExtractError(
            InstagramErrorCode.NOT_POST_URL,
            "Please use Instagram /p/ /reel/ or /tv/ post links.",
            status_code=400,
        )

    return cleaned


def _headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,th;q=0.8,zh-CN;q=0.7",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }


async def _fetch_html(url: str) -> tuple[str, str]:
    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        response = await client.get(url, headers=_headers())

    if response.status_code >= 400:
        raise InstagramExtractError(
            InstagramErrorCode.INTERNAL,
            f"Instagram returned HTTP {response.status_code}",
            status_code=502,
            details={"status_code": response.status_code},
        )

    response.encoding = "utf-8"
    return str(response.url), response.text


async def _fetch_oembed(url: str) -> dict[str, Any] | None:
    api = f"https://www.instagram.com/api/v1/oembed/?url={quote(url, safe='')}"
    timeout = httpx.Timeout(15.0, connect=8.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(api, headers=_headers())
    except Exception:
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def _fetch_embed_html(shortcode: str) -> str | None:
    url = f"https://www.instagram.com/reel/{shortcode}/embed"
    timeout = httpx.Timeout(20.0, connect=8.0)
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(url, headers=headers)
    except Exception:
        return None
    if response.status_code != 200:
        return None
    response.encoding = "utf-8"
    return response.text


async def _fetch_media_info(shortcode: str) -> dict[str, Any] | None:
    headers = {
        **_headers(),
        "X-IG-App-ID": "936619743392459",
        "Accept": "*/*",
        "Referer": f"https://www.instagram.com/reel/{shortcode}/",
    }
    timeout = httpx.Timeout(15.0, connect=8.0)
    endpoints = [
        f"https://www.instagram.com/api/v1/media/{shortcode}/info/",
        f"https://i.instagram.com/api/v1/media/{shortcode}/info/",
    ]
    for endpoint in endpoints:
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                response = await client.get(endpoint, headers=headers)
        except Exception:
            continue
        if response.status_code != 200:
            continue
        try:
            payload = response.json()
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        items = payload.get("items")
        if isinstance(items, list) and items and isinstance(items[0], dict):
            return items[0]
    return None


async def _fetch_profile_info(username: str) -> dict[str, Any] | None:
    handle = (username or "").strip().lstrip("@")
    if not handle:
        return None
    headers = {
        **_headers(),
        "X-IG-App-ID": "936619743392459",
        "Accept": "*/*",
        "Referer": f"https://www.instagram.com/{handle}/",
    }
    endpoint = f"https://www.instagram.com/api/v1/users/web_profile_info/?username={quote(handle, safe='')}"
    timeout = httpx.Timeout(15.0, connect=8.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(endpoint, headers=headers)
    except Exception:
        return None
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    user = (payload.get("data") or {}).get("user")
    return user if isinstance(user, dict) else None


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
    text = (token or "").strip()
    if not text:
        return None
    text = text.replace(" ", "")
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

    compact = re.search(
        r"(\d+(?:[.,]\d+)?)\s*(k|m|b|t|thousand|million|billion|trillion|万|萬|亿|億|ล้าน)\b",
        raw,
        flags=re.IGNORECASE,
    )
    if compact:
        base = _parse_number_token(compact.group(1)) or 0.0
        suffix = compact.group(2).lower()
        multiplier = {
            "k": 1_000,
            "m": 1_000_000,
            "b": 1_000_000_000,
            "t": 1_000_000_000_000,
            "thousand": 1_000,
            "million": 1_000_000,
            "billion": 1_000_000_000,
            "trillion": 1_000_000_000_000,
            "万": 10_000,
            "萬": 10_000,
            "亿": 100_000_000,
            "億": 100_000_000,
            "ล้าน": 1_000_000,
        }.get(suffix, 1)
        if base > 0:
            return int(base * multiplier)

    return _to_int(raw)


def _looks_mojibake(text: str | None) -> bool:
    if not text:
        return False
    return bool(re.search(r"(Ã|Â|à¸|ðŸ|â€™|â€œ|â€)", text))


def _normalize_published_iso(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if re.match(r"^\d{10}$", text):
        try:
            return datetime.fromtimestamp(int(text), tz=timezone.utc).isoformat()
        except Exception:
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
            for part in data:
                if isinstance(part, dict):
                    items.append(part)
        elif isinstance(data, dict):
            graph = data.get("@graph")
            if isinstance(graph, list):
                for part in graph:
                    if isinstance(part, dict):
                        items.append(part)
            items.append(data)
    return items


def _pick_post_json_ld(items: list[dict[str, Any]]) -> dict[str, Any]:
    for item in items:
        t = item.get("@type")
        if isinstance(t, list):
            joined = " ".join(str(x) for x in t)
        else:
            joined = str(t or "")
        low = joined.lower()
        if any(key in low for key in ("videoobject", "imageobject", "socialmediaposting")):
            return item
    return {}


def _extract_stat_from_html(html: str, patterns: list[str]) -> int | None:
    for pattern in patterns:
        m = re.search(pattern, html)
        if not m:
            continue
        value = _to_count_int(m.group(1))
        if value is not None:
            return value
    return None


def _extract_stat_from_embed_html(embed_html: str, keys: tuple[str, ...]) -> int | None:
    if not embed_html:
        return None
    for key in keys:
        patterns = [
            rf'\\"{re.escape(key)}\\"\s*:\s*(\d+)',
            rf'"{re.escape(key)}"\s*:\s*(\d+)',
        ]
        for pattern in patterns:
            m = re.search(pattern, embed_html)
            if m:
                value = _to_int(m.group(1))
                if value is not None:
                    return value
    return None


def _extract_string_from_embed_html(embed_html: str, keys: tuple[str, ...]) -> str | None:
    if not embed_html:
        return None
    for key in keys:
        patterns = [
            rf'\\"{re.escape(key)}\\"\s*:\s*\\"([^"]+)\\"',
            rf'"{re.escape(key)}"\s*:\s*"([^"]+)"',
        ]
        for pattern in patterns:
            m = re.search(pattern, embed_html)
            if not m:
                continue
            raw = m.group(1)
            value = _json_unescape(raw) if "\\" in raw else raw
            value = (value or "").replace("\\/", "/").strip()
            if value:
                return value
    return None


def _json_unescape(text: str) -> str:
    try:
        return json.loads(f"\"{text}\"")
    except Exception:
        return text


def _extract_caption_from_html(html: str) -> str | None:
    patterns = [
        r'"edge_media_to_caption"\s*:\s*\{"edges":\[\{"node":\{"text":"(.*?)"\}\}\]\}',
        r'"caption"\s*:\s*\{"text":"(.*?)"',
    ]
    for pattern in patterns:
        m = re.search(pattern, html)
        if m:
            return _json_unescape(m.group(1))
    return None


def _extract_og_description_stats(desc: str) -> tuple[int | None, int | None, int | None]:
    if not desc:
        return None, None, None

    number = r"\d+(?:[.,]\d+)?(?:\s*(?:k|m|b|t|thousand|million|billion|trillion|万|萬|亿|億|ล้าน))?"

    likes = None
    comments = None
    views = None

    like_m = re.search(rf"({number})\s*(likes?|reactions?|心情|ถูกใจ)", desc, flags=re.IGNORECASE)
    if like_m:
        likes = _to_count_int(like_m.group(1))

    comment_m = re.search(rf"({number})\s*(comments?|评论|ความคิดเห็น)", desc, flags=re.IGNORECASE)
    if comment_m:
        comments = _to_count_int(comment_m.group(1))

    view_m = re.search(rf"({number})\s*(views?|播放|รับชม)", desc, flags=re.IGNORECASE)
    if view_m:
        views = _to_count_int(view_m.group(1))

    return views, likes, comments


def _extract_og_description_date(desc: str) -> str | None:
    if not desc:
        return None
    m = re.search(r"\bon\s+([A-Za-z]{3,9}\s+\d{1,2},\s+\d{4})", desc)
    if not m:
        return None
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            dt = datetime.strptime(m.group(1), fmt).replace(tzinfo=timezone.utc)
            return dt.isoformat()
        except ValueError:
            continue
    return None


def _quality_score(
    shortcode: str | None,
    title: str | None,
    description: str | None,
    cover: str | None,
) -> int:
    score = 0
    if shortcode:
        score += 2
    if title:
        score += 2
    if description:
        score += 1
    if cover:
        score += 1
    return score


async def extract_public_post(url: str) -> dict[str, Any]:
    validated_url = _validate_url(url)
    resolved_url, html = await _fetch_html(validated_url)
    soup = BeautifulSoup(html, "html.parser")

    shortcode = extract_shortcode_hint(validated_url) or extract_shortcode_hint(resolved_url)
    if not shortcode:
        raise InstagramExtractError(
            InstagramErrorCode.PARSE_FAILED,
            "Could not parse Instagram shortcode from URL.",
            status_code=502,
        )

    title = (
        (soup.find("meta", attrs={"property": "og:title"}) or {}).get("content")
        or (soup.find("meta", attrs={"name": "title"}) or {}).get("content")
        or ""
    )
    description = (
        (soup.find("meta", attrs={"property": "og:description"}) or {}).get("content")
        or (soup.find("meta", attrs={"name": "description"}) or {}).get("content")
        or ""
    )
    cover = ((soup.find("meta", attrs={"property": "og:image"}) or {}).get("content") or "").strip()
    video_url = ((soup.find("meta", attrs={"property": "og:video"}) or {}).get("content") or "").strip()

    json_ld_items = _extract_json_ld_items(soup)
    post_ld = _pick_post_json_ld(json_ld_items)
    if not title:
        title = str(post_ld.get("name") or post_ld.get("headline") or "").strip()
    if not description:
        description = str(post_ld.get("description") or "").strip()
    if not cover:
        cover = str(post_ld.get("thumbnailUrl") or post_ld.get("image") or "").strip()
    if not video_url:
        video_url = str(post_ld.get("contentUrl") or "").strip()

    oembed = await _fetch_oembed(validated_url)
    embed_html = await _fetch_embed_html(shortcode)
    media_info = await _fetch_media_info(shortcode)
    if isinstance(oembed, dict):
        oembed_title = str(oembed.get("title") or "").strip()
        if oembed_title and (not title or _looks_mojibake(title)):
            title = oembed_title
        if not description and oembed_title:
            description = oembed_title
        oembed_thumb = str(oembed.get("thumbnail_url") or "").strip()
        if oembed_thumb:
            cover = oembed_thumb

    caption = _extract_caption_from_html(html)
    if caption and (not description or len(description) < len(caption)):
        description = caption

    published_raw = (
        (soup.find("meta", attrs={"property": "article:published_time"}) or {}).get("content")
        or str(post_ld.get("uploadDate") or post_ld.get("datePublished") or "").strip()
    )
    if not published_raw:
        m = re.search(r'"taken_at_timestamp"\s*:\s*(\d{10})', html)
        if m:
            published_raw = m.group(1)
    published_iso = _normalize_published_iso(published_raw)

    likes = _extract_stat_from_html(
        html,
        [
            r'"edge_media_preview_like"\s*:\s*\{"count"\s*:\s*(\d+)',
            r'"edge_liked_by"\s*:\s*\{"count"\s*:\s*(\d+)',
            r'"like_count"\s*:\s*(\d+)',
        ],
    )
    comments = _extract_stat_from_html(
        html,
        [
            r'"edge_media_to_comment"\s*:\s*\{"count"\s*:\s*(\d+)',
            r'"comment_count"\s*:\s*(\d+)',
        ],
    )
    views = _extract_stat_from_html(
        html,
        [
            r'"video_view_count"\s*:\s*(\d+)',
            r'"play_count"\s*:\s*(\d+)',
        ],
    )

    og_views, og_likes, og_comments = _extract_og_description_stats(description)
    if views is None:
        views = og_views
    if likes is None:
        likes = og_likes
    if comments is None:
        comments = og_comments
    if published_iso is None:
        published_iso = _extract_og_description_date(description)

    if embed_html:
        if views is None:
            views = _extract_stat_from_embed_html(embed_html, ("video_view_count", "video_views", "play_count"))
        if likes is None:
            likes = _extract_stat_from_embed_html(embed_html, ("likes_count", "like_count"))
        if comments is None:
            comments = _extract_stat_from_embed_html(embed_html, ("comments_count", "comment_count", "commenter_count"))
        if published_iso is None:
            ts = _extract_stat_from_embed_html(embed_html, ("taken_at_timestamp", "taken_at"))
            if ts:
                published_iso = _normalize_published_iso(str(ts))
        if not cover:
            cover = _extract_string_from_embed_html(embed_html, ("display_url", "thumbnail_src")) or cover
        if not video_url:
            video_url = _extract_string_from_embed_html(embed_html, ("video_url",)) or video_url

    if isinstance(media_info, dict):
        if likes is None:
            likes = _to_int(media_info.get("like_count"))
        if comments is None:
            comments = _to_int(media_info.get("comment_count"))
        if views is None:
            views = _to_int(media_info.get("play_count")) or _to_int(media_info.get("view_count"))
        if not published_iso:
            published_iso = _normalize_published_iso(str(media_info.get("taken_at") or ""))
        if not cover:
            image_versions = media_info.get("image_versions2")
            if isinstance(image_versions, dict):
                candidates = image_versions.get("candidates")
                if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
                    cover = str(candidates[0].get("url") or "").strip()
        if not video_url:
            versions = media_info.get("video_versions")
            if isinstance(versions, list) and versions and isinstance(versions[0], dict):
                video_url = str(versions[0].get("url") or "").strip()

    author_id = None
    author_username = None
    author_url = None
    author_followers = None
    author_posts = None

    owner_match = re.search(r'"owner"\s*:\s*\{"id":"(\d+)","username":"([^"]+)"', html)
    if owner_match:
        author_id = owner_match.group(1)
        author_username = owner_match.group(2)
        author_url = f"https://www.instagram.com/{author_username}/"

    raw_author = post_ld.get("author")
    if isinstance(raw_author, dict):
        if not author_username:
            author_username = str(raw_author.get("alternateName") or raw_author.get("name") or "").strip() or None
        if not author_url:
            author_url = str(raw_author.get("url") or raw_author.get("@id") or "").strip() or None

    if isinstance(oembed, dict):
        if not author_username:
            author_username = str(oembed.get("author_name") or "").strip() or None
        if not author_url:
            author_url = str(oembed.get("author_url") or "").strip() or None

    if isinstance(media_info, dict):
        user = media_info.get("user")
        if isinstance(user, dict):
            if not author_id:
                author_id = str(user.get("pk") or "").strip() or None
            if not author_username:
                author_username = str(user.get("username") or "").strip() or None
            if not author_url and author_username:
                author_url = f"https://www.instagram.com/{author_username}/"
            if author_followers is None:
                author_followers = _to_int(user.get("follower_count"))
            if author_posts is None:
                author_posts = _to_int(user.get("media_count"))

    if not author_username:
        author_username = _extract_author_hint(author_url or "") or _extract_author_hint(resolved_url) or _extract_author_hint(validated_url)
    if not author_url and author_username:
        author_url = f"https://www.instagram.com/{author_username}/"

    if author_username and (author_followers is None or author_posts is None or not author_id):
        profile_user = await _fetch_profile_info(author_username)
        if isinstance(profile_user, dict):
            if not author_id:
                author_id = str(profile_user.get("id") or profile_user.get("pk") or "").strip() or None
            if not author_username:
                author_username = str(profile_user.get("username") or "").strip() or None
            if not author_url and author_username:
                author_url = f"https://www.instagram.com/{author_username}/"
            if author_followers is None:
                author_followers = _to_int(((profile_user.get("edge_followed_by") or {}).get("count")))
            if author_posts is None:
                author_posts = _to_int(((profile_user.get("edge_owner_to_timeline_media") or {}).get("count")))

    quality = _quality_score(shortcode, title, description, cover)
    if quality < 3:
        raise InstagramExtractError(
            InstagramErrorCode.PARSE_FAILED,
            "Unable to parse enough public fields from this Instagram URL.",
            status_code=502,
            details={"quality_score": quality},
        )

    return {
        "platform": "instagram",
        "input_url": validated_url,
        "resolved_url": resolved_url,
        "shortcode": shortcode,
        "title": title or None,
        "description": description or None,
        "published_time_iso_utc": published_iso,
        "published_time_raw": published_raw or None,
        "stats": {
            "views": views,
            "likes": likes,
            "comments": comments,
        },
        "author": {
            "id": author_id,
            "username": author_username,
            "url": author_url,
            "followers": author_followers,
            "posts": author_posts,
        },
        "media": {
            "cover": cover or None,
            "video_url": video_url or None,
        },
        "source_script": "og/meta+jsonld",
        "fetch_method": "httpx",
        "quality_score": quality,
        "extracted_at_utc": datetime.now(tz=timezone.utc).isoformat(),
    }
