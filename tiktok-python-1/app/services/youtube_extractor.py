from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

import httpx
from bs4 import BeautifulSoup


YOUTUBE_HOST_PATTERN = re.compile(r"(^|\.)youtube\.com$", re.IGNORECASE)
YOUTUBE_SHORT_HOSTS = {"youtu.be"}
VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,20}$")


class YouTubeErrorCode:
    INVALID_URL = "INVALID_URL"
    NOT_VIDEO_URL = "NOT_VIDEO_URL"
    NOT_FOUND = "NOT_FOUND"
    PARSE_FAILED = "PARSE_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL = "INTERNAL"


@dataclass
class YouTubeExtractError(RuntimeError):
    code: str
    message: str
    status_code: int = 400
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.message


def extract_video_id_hint(url: str) -> str | None:
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return None

    host = (parsed.hostname or "").lower()
    path_parts = [p for p in parsed.path.split("/") if p]

    if host in YOUTUBE_SHORT_HOSTS and path_parts:
        candidate = path_parts[0]
        return candidate if VIDEO_ID_PATTERN.match(candidate) else None

    if YOUTUBE_HOST_PATTERN.search(host):
        if parsed.path == "/watch":
            query = parse_qs(parsed.query)
            candidate = (query.get("v") or [None])[0]
            if candidate and VIDEO_ID_PATTERN.match(candidate):
                return candidate

        for prefix in ("shorts", "embed", "live", "v"):
            if len(path_parts) >= 2 and path_parts[0].lower() == prefix:
                candidate = path_parts[1]
                if VIDEO_ID_PATTERN.match(candidate):
                    return candidate

    return None


def _extract_channel_hint(url: str) -> tuple[str | None, str | None]:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None, None
    host = (parsed.hostname or "").lower()
    if not (YOUTUBE_HOST_PATTERN.search(host) or host in YOUTUBE_SHORT_HOSTS):
        return None, None

    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None, None

    first = parts[0]
    if first.startswith("@"):
        handle = first.lstrip("@")
        if handle:
            return handle, f"https://www.youtube.com/@{handle}"
        return None, None

    if first in {"channel", "c", "user"} and len(parts) >= 2:
        token = parts[1].strip()
        if not token:
            return None, None
        if first == "channel":
            return token, f"https://www.youtube.com/channel/{token}"
        if first == "c":
            return token, f"https://www.youtube.com/c/{token}"
        return token, f"https://www.youtube.com/user/{token}"

    return None, None


def _validate_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)

    if parsed.scheme not in {"http", "https"}:
        raise YouTubeExtractError(
            YouTubeErrorCode.INVALID_URL,
            "无效链接格式，请输入完整的 http/https YouTube 链接。",
            status_code=400,
        )

    host = (parsed.hostname or "").lower()
    if not (YOUTUBE_HOST_PATTERN.search(host) or host in YOUTUBE_SHORT_HOSTS):
        raise YouTubeExtractError(
            YouTubeErrorCode.INVALID_URL,
            "仅支持 YouTube 视频链接。",
            status_code=400,
        )

    if not extract_video_id_hint(cleaned):
        raise YouTubeExtractError(
            YouTubeErrorCode.NOT_VIDEO_URL,
            "该链接不是 YouTube 视频链接（请使用 watch/shorts/youtu.be 链接）。",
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
    response.encoding = "utf-8"

    if response.status_code >= 400:
        raise YouTubeExtractError(
            YouTubeErrorCode.INTERNAL,
            f"YouTube 返回 HTTP {response.status_code}",
            status_code=502,
            details={"status_code": response.status_code},
        )

    return str(response.url), response.text


def _extract_json_object_after_marker(text: str, marker: str) -> dict[str, Any] | None:
    idx = text.find(marker)
    if idx < 0:
        return None

    start = text.find("{", idx)
    if start < 0:
        return None

    depth = 0
    in_string = False
    escaped = False
    end = -1

    for pos in range(start, len(text)):
        ch = text[pos]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = pos
                break

    if end < 0:
        return None

    blob = text[start : end + 1]
    try:
        parsed = json.loads(blob)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _append_query(url: str, extra_params: dict[str, str]) -> str:
    parsed = urlparse(url)
    query_map = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query_map.update(extra_params)
    new_query = urlencode(query_map, doseq=True)
    return parsed._replace(query=new_query).geturl()


def _extract_player_response(html: str) -> dict[str, Any] | None:
    markers = (
        "var ytInitialPlayerResponse = ",
        "ytInitialPlayerResponse = ",
        "window['ytInitialPlayerResponse'] = ",
    )
    for marker in markers:
        payload = _extract_json_object_after_marker(html, marker)
        if payload:
            return payload
    return None


def _extract_initial_data(html: str) -> dict[str, Any] | None:
    markers = (
        "var ytInitialData = ",
        "ytInitialData = ",
        "window['ytInitialData'] = ",
    )
    for marker in markers:
        payload = _extract_json_object_after_marker(html, marker)
        if payload:
            return payload
    return None


def _pick_best_thumbnail(thumbnails: Any) -> str | None:
    if not isinstance(thumbnails, list):
        return None
    best_url = None
    best_area = -1
    for item in thumbnails:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        width = int(item.get("width") or 0)
        height = int(item.get("height") or 0)
        area = width * height
        if isinstance(url, str) and url and area >= best_area:
            best_url = url
            best_area = area
    return best_url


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


def _extract_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, dict):
        simple = value.get("simpleText")
        if isinstance(simple, (str, int, float)):
            return str(simple)
        runs = value.get("runs")
        if isinstance(runs, list):
            parts: list[str] = []
            for item in runs:
                if not isinstance(item, dict):
                    continue
                text = item.get("text")
                if text is not None:
                    parts.append(str(text))
            if parts:
                return "".join(parts)
    return ""


def _to_count_int(value: Any) -> int | None:
    text = _extract_text(value).strip()
    if not text and value is not None:
        text = str(value).strip()
    if not text:
        return None

    text = text.replace("\xa0", " ").replace("\u202f", " ").strip()
    compact = re.search(
        r"(\d+(?:[.,]\d+)?)\s*(K|M|B|T|k|m|b|t|thousand|million|billion|trillion)\b",
        text,
    )
    if compact:
        raw_num = compact.group(1).strip()
        suffix = compact.group(2)
        if raw_num.count(",") == 1 and "." not in raw_num and len(raw_num.split(",")[1]) <= 2:
            raw_num = raw_num.replace(",", ".")
        else:
            raw_num = raw_num.replace(",", "")
        try:
            base = float(raw_num)
        except ValueError:
            base = 0.0
        if base > 0:
            multiplier = {
                "K": 1_000,
                "M": 1_000_000,
                "B": 1_000_000_000,
                "T": 1_000_000_000_000,
                "THOUSAND": 1_000,
                "MILLION": 1_000_000,
                "BILLION": 1_000_000_000,
                "TRILLION": 1_000_000_000_000,
            }.get(suffix.upper(), 1)
            return int(base * multiplier)

    plain = re.search(r"\d[\d,.\s]*", text)
    if plain:
        token = plain.group(0).replace(" ", "")
        if token.count(",") and token.count("."):
            token = token.replace(",", "")
        elif token.count(",") and token.count(".") == 0:
            chunks = token.split(",")
            if len(chunks) > 1 and all(len(part) == 3 for part in chunks[1:]):
                token = "".join(chunks)
            elif len(chunks) == 2 and len(chunks[1]) <= 2:
                token = token.replace(",", ".")
        elif token.count(".") and token.count(",") == 0:
            chunks = token.split(".")
            if len(chunks) > 1 and all(len(part) == 3 for part in chunks[1:]):
                token = "".join(chunks)
        try:
            return int(float(token))
        except ValueError:
            pass

    return _to_int(text)


def _parse_iso_duration_to_seconds(raw: str | None) -> int | None:
    if not raw:
        return None
    # Example: PT3M34S
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", raw)
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def _extract_interaction_counts(soup: BeautifulSoup) -> tuple[int | None, int | None]:
    like_count: int | None = None
    view_count: int | None = None

    for node in soup.find_all(attrs={"itemprop": "interactionStatistic"}):
        if not hasattr(node, "find"):
            continue
        action = node.find(attrs={"itemprop": "interactionType"})
        count = node.find(attrs={"itemprop": "userInteractionCount"})
        action_value = ""
        if action:
            action_value = str(action.get("content") or action.get("href") or "")
        count_value = _to_count_int(count.get("content")) if count else None

        if "LikeAction" in action_value and count_value is not None:
            like_count = count_value
        elif "WatchAction" in action_value and count_value is not None:
            view_count = count_value

    return like_count, view_count


def _extract_comment_count(initial_data: dict[str, Any] | None) -> int | None:
    if not initial_data:
        return None

    # New watch pages often expose total comments in engagement panel header.
    panels = initial_data.get("engagementPanels")
    if isinstance(panels, list):
        for panel in panels:
            if not isinstance(panel, dict):
                continue
            renderer = panel.get("engagementPanelSectionListRenderer")
            if not isinstance(renderer, dict):
                continue
            identity = f"{renderer.get('targetId') or ''} {renderer.get('panelIdentifier') or ''}".lower()
            if "comment" not in identity:
                continue
            header = renderer.get("header", {}).get("engagementPanelTitleHeaderRenderer", {})
            if isinstance(header, dict):
                for key in ("contextualInfo", "countText", "title"):
                    parsed = _to_count_int(header.get(key))
                    if parsed is not None:
                        return parsed

    stack: list[tuple[str, Any]] = [("", initial_data)]
    while stack:
        path, node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                low = str(key).lower()
                current_path = f"{path}.{low}" if path else low
                if low == "commentcount":
                    parsed = _to_count_int(value)
                    if parsed is not None:
                        return parsed
                elif low in {"contextualinfo", "counttext", "title"} and "comment" in current_path:
                    parsed = _to_count_int(value)
                    if parsed is not None:
                        return parsed
                stack.append((current_path, value))
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                stack.append((f"{path}[{idx}]", item))

    return None


def _extract_comment_count_from_html(html: str) -> int | None:
    patterns = [
        r'"engagementPanelTitleHeaderRenderer"\s*:\s*\{.{0,1400}?"contextualInfo"\s*:\s*\{.{0,300}?"text"\s*:\s*"([^"]+)"',
        r'"commentsEntryPointHeaderRenderer"\s*:\s*\{.{0,1200}?"commentCount"\s*:\s*\{.{0,300}?"text"\s*:\s*"([^"]+)"',
        r'"commentsEntryPointHeaderRenderer"\s*:\s*\{.{0,1200}?"commentCount"\s*:\s*\{.{0,300}?"simpleText"\s*:\s*"([^"]+)"',
        r'"commentCount"\s*:\s*\{.{0,200}?"simpleText"\s*:\s*"([^"]+)"',
        r'"commentCountText"\s*:\s*\{.{0,200}?"simpleText"\s*:\s*"([^"]+)"',
    ]
    for pattern in patterns:
        match = re.search(pattern, html, flags=re.DOTALL)
        if not match:
            continue
        parsed = _to_count_int(match.group(1))
        if parsed is not None:
            return parsed
    return None


def _extract_channel_counts_from_initial_data(initial_data: dict[str, Any] | None) -> tuple[int | None, int | None]:
    if not initial_data:
        return None, None

    subscribers: int | None = None
    videos: int | None = None
    stack: list[tuple[str, Any]] = [("", initial_data)]
    text_keys = {"simpletext", "text", "label", "title", "accessibilitylabel"}

    while stack and (subscribers is None or videos is None):
        path, node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                low = str(key).lower()
                current_path = f"{path}.{low}" if path else low

                if subscribers is None and low in {"subscribercounttext", "subscribercount"}:
                    parsed = _to_count_int(value)
                    if parsed is not None:
                        subscribers = parsed

                if videos is None and low in {"videocounttext", "videoscounttext", "videocount"}:
                    parsed = _to_count_int(value)
                    if parsed is not None:
                        videos = parsed

                if subscribers is None and low in text_keys and "subscriber" in current_path:
                    parsed = _to_count_int(value)
                    if parsed is not None:
                        subscribers = parsed

                stack.append((current_path, value))
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                stack.append((f"{path}[{idx}]", item))

    return subscribers, videos


def _extract_count_from_patterns(html: str, patterns: list[str]) -> int | None:
    for pattern in patterns:
        for match in re.finditer(pattern, html, flags=re.DOTALL | re.IGNORECASE):
            parsed = _to_count_int(match.group(1))
            if parsed is not None:
                return parsed
    return None


def _extract_channel_counts_from_html(html: str) -> tuple[int | None, int | None]:
    subscribers: int | None = None
    videos: int | None = None

    pair = re.search(
        r'"metadataParts"\s*:\s*\[\s*\{"text"\s*:\s*\{"content"\s*:\s*"([^"]*subscribers[^"]*)".{0,500}?'
        r'"text"\s*:\s*\{"content"\s*:\s*"([^"]*video(?:s)?[^"]*)"',
        html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if pair:
        subscribers = _to_count_int(pair.group(1))
        videos = _to_count_int(pair.group(2))

    if subscribers is None:
        subscribers = _extract_count_from_patterns(
            html,
            [
                r'"subscriberCountText"\s*:\s*\{.{0,600}?"simpleText"\s*:\s*"([^"]+)"',
                r'"subscriberCountText"\s*:\s*\{.{0,900}?"label"\s*:\s*"([^"]+)"',
                r'"metadataParts"\s*:\s*\[.{0,700}?"content"\s*:\s*"([^"]*subscribers[^"]*)"',
                r'"accessibilityLabel"\s*:\s*"([^"]*subscribers[^"]*)"',
            ],
        )

    if videos is None:
        videos = _extract_count_from_patterns(
            html,
            [
                r'"videoCountText"\s*:\s*\{.{0,600}?"simpleText"\s*:\s*"([^"]+)"',
                r'"videosCountText"\s*:\s*\{.{0,600}?"simpleText"\s*:\s*"([^"]+)"',
                r'"metadataParts"\s*:\s*\[.{0,700}?"content"\s*:\s*"([^"]*video(?:s)?[^"]*)"',
                r'"accessibilityLabel"\s*:\s*"([^"]*video(?:s)?[^"]*)"',
            ],
        )

    return subscribers, videos


async def _fetch_channel_counts(channel_url: str) -> tuple[int | None, int | None]:
    if not channel_url:
        return None, None

    target_url = _append_query(channel_url, {"hl": "en", "persist_hl": "1"})
    _, html = await _fetch_html(target_url)
    initial_data = _extract_initial_data(html)

    subscribers, videos = _extract_channel_counts_from_initial_data(initial_data)
    if subscribers is None or videos is None:
        html_subscribers, html_videos = _extract_channel_counts_from_html(html)
        if subscribers is None:
            subscribers = html_subscribers
        if videos is None:
            videos = html_videos
    return subscribers, videos


def _normalize_published_iso(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None

    # 2024-01-01 (date only)
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        return f"{text}T00:00:00+00:00"

    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def _quality_score(
    video_id: str | None,
    title: str | None,
    description: str | None,
    views: int | None,
    duration_seconds: int | None,
    cover: str | None,
) -> int:
    score = 0
    if video_id:
        score += 2
    if title:
        score += 2
    if description:
        score += 1
    if views is not None:
        score += 1
    if duration_seconds is not None:
        score += 1
    if cover:
        score += 1
    return score


async def extract_public_video(url: str) -> dict[str, Any]:
    validated_url = _validate_url(url)
    resolved_url, html = await _fetch_html(validated_url)

    soup = BeautifulSoup(html, "html.parser")
    player = _extract_player_response(html)
    initial_data = _extract_initial_data(html)

    if not player:
        raise YouTubeExtractError(
            YouTubeErrorCode.PARSE_FAILED,
            "未找到 ytInitialPlayerResponse，无法解析视频数据。",
            status_code=502,
        )

    playability = player.get("playabilityStatus") if isinstance(player.get("playabilityStatus"), dict) else {}
    playability_status = str(playability.get("status") or "")
    if playability_status and playability_status not in {"OK", "LIVE_STREAM_OFFLINE"}:
        reason = playability.get("reason") or "Video unavailable"
        raise YouTubeExtractError(
            YouTubeErrorCode.NOT_FOUND,
            f"YouTube 视频不可用: {reason}",
            status_code=404,
            details={"playability_status": playability_status},
        )

    video_details = player.get("videoDetails") if isinstance(player.get("videoDetails"), dict) else {}
    micro = player.get("microformat", {}).get("playerMicroformatRenderer", {})
    if not isinstance(micro, dict):
        micro = {}

    hint_video_id = extract_video_id_hint(validated_url)
    video_id = str(video_details.get("videoId") or extract_video_id_hint(resolved_url) or hint_video_id or "")
    if not video_id:
        raise YouTubeExtractError(
            YouTubeErrorCode.PARSE_FAILED,
            "无法解析 YouTube 视频 ID。",
            status_code=502,
        )

    if hint_video_id and video_id != hint_video_id:
        raise YouTubeExtractError(
            YouTubeErrorCode.PARSE_FAILED,
            "解析视频 ID 与输入链接不一致。",
            status_code=502,
            details={"input_video_id": hint_video_id, "parsed_video_id": video_id},
        )

    title = str(video_details.get("title") or "").strip()
    if not title:
        title_tag = soup.find("meta", attrs={"name": "title"})
        title = str(title_tag.get("content") or "").strip() if title_tag else ""
    if not title:
        og_title = soup.find("meta", attrs={"property": "og:title"})
        title = str(og_title.get("content") or "").strip() if og_title else ""

    description = str(video_details.get("shortDescription") or "").strip()
    if not description:
        desc_tag = soup.find("meta", attrs={"name": "description"})
        description = str(desc_tag.get("content") or "").strip() if desc_tag else ""

    # Cover and dimensions
    cover = _pick_best_thumbnail(video_details.get("thumbnail", {}).get("thumbnails"))
    if not cover:
        og_img = soup.find("meta", attrs={"property": "og:image"})
        cover = str(og_img.get("content") or "").strip() if og_img else ""
    og_w = soup.find("meta", attrs={"property": "og:image:width"})
    og_h = soup.find("meta", attrs={"property": "og:image:height"})
    width = _to_int(og_w.get("content")) if og_w else None
    height = _to_int(og_h.get("content")) if og_h else None
    ratio = f"{width}:{height}" if width and height else None

    # Published time
    published_raw = str(micro.get("publishDate") or micro.get("uploadDate") or "")
    if not published_raw:
        date_tag = soup.find("meta", attrs={"itemprop": "datePublished"})
        published_raw = str(date_tag.get("content") or "").strip() if date_tag else ""
    published_iso = _normalize_published_iso(published_raw)

    # Duration
    duration_seconds = _to_int(video_details.get("lengthSeconds"))
    if duration_seconds is None:
        duration_tag = soup.find("meta", attrs={"itemprop": "duration"})
        duration_seconds = _parse_iso_duration_to_seconds(str(duration_tag.get("content") or "") if duration_tag else None)

    # Author/channel
    channel_name = str(video_details.get("author") or "").strip()
    channel_id = str(video_details.get("channelId") or "").strip() or None
    author_tag = soup.find(attrs={"itemprop": "author"})
    channel_url = None
    if author_tag and hasattr(author_tag, "find"):
        name_tag = author_tag.find(attrs={"itemprop": "name"})
        url_tag = author_tag.find(attrs={"itemprop": "url"})
        if name_tag and not channel_name:
            channel_name = str(name_tag.get("content") or "").strip()
        if url_tag:
            channel_url = str(url_tag.get("href") or "").strip() or None

    channel_hint, channel_hint_url = _extract_channel_hint(resolved_url)
    if not channel_hint:
        channel_hint, channel_hint_url = _extract_channel_hint(validated_url)
    if not channel_name and channel_hint:
        channel_name = channel_hint
    if not channel_url and channel_hint_url:
        channel_url = channel_hint_url
    if not channel_url and channel_id:
        channel_url = f"https://www.youtube.com/channel/{channel_id}"

    subscribers, videos = _extract_channel_counts_from_initial_data(initial_data)
    if subscribers is None or videos is None:
        html_subscribers, html_videos = _extract_channel_counts_from_html(html)
        if subscribers is None:
            subscribers = html_subscribers
        if videos is None:
            videos = html_videos
    if (subscribers is None or videos is None) and channel_url:
        try:
            channel_subscribers, channel_videos = await _fetch_channel_counts(channel_url)
            if subscribers is None:
                subscribers = channel_subscribers
            if videos is None:
                videos = channel_videos
        except Exception:
            pass

    # Stats
    likes_schema, views_schema = _extract_interaction_counts(soup)
    views = _to_int(video_details.get("viewCount")) or views_schema
    likes = likes_schema
    comments = _extract_comment_count(initial_data)
    if comments is None:
        comments = _extract_comment_count_from_html(html)
    if comments is None:
        retry_url = _append_query(resolved_url, {"hl": "en", "persist_hl": "1"})
        try:
            _, retry_html = await _fetch_html(retry_url)
            retry_initial = _extract_initial_data(retry_html)
            comments = _extract_comment_count(retry_initial)
            if comments is None:
                comments = _extract_comment_count_from_html(retry_html)
        except Exception:
            comments = None

    quality = _quality_score(video_id, title, description, views, duration_seconds, cover)
    if quality < 4:
        raise YouTubeExtractError(
            YouTubeErrorCode.PARSE_FAILED,
            "可用字段不足，解析质量偏低。",
            status_code=502,
            details={"quality_score": quality},
        )

    return {
        "platform": "youtube",
        "input_url": validated_url,
        "resolved_url": resolved_url,
        "video_id": video_id,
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
            "id": channel_id,
            "name": channel_name or None,
            "channel_url": channel_url,
            "subscribers": subscribers,
            "videos": videos,
        },
        "video": {
            "duration_seconds": duration_seconds,
            "width": width,
            "height": height,
            "ratio": ratio,
            "cover": cover or None,
            "dynamic_cover": None,
            "play_url": None,
            "download_url": None,
        },
        "source_script": "ytInitialPlayerResponse",
        "fetch_method": "httpx",
        "quality_score": quality,
        "extracted_at_utc": datetime.now(tz=timezone.utc).isoformat(),
    }
