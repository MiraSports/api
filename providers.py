from __future__ import annotations

import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit


USER_AGENT = "StreamControl/0.1 (authorized channel catalogue)"
JAGO_USER_AGENT = "Mozilla/5.0 (compatible; AuthorizedChannelCatalog/1.0)"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_PLAYLIST_BYTES = 1024 * 1024
JAGO_PAGE_SIZE = 100
JAGO_CHANNEL_WORKERS = 3
SM_IPTV_M3U_URL = (
    "https://raw.githubusercontent.com/sm-monirulislam/SM-IPTV/main/ottpl_sm.m3u"
)
SM_IPTV_STREAM_HOSTS = {
    "drk6xq0vhn.gpcdn.net",
    "2nd.sm-monirul.top",
}


class ProviderError(RuntimeError):
    """Raised when a provider catalogue cannot be collected safely."""


class IncompleteCatalogueError(ProviderError):
    """Raised when pagination did not reach a confirmed final page."""


def _allowed_port(parsed: urllib.parse.SplitResult) -> bool:
    try:
        return parsed.port in (None, 443)
    except ValueError:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class _AllowlistedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: set[str]) -> None:
        self.allowed_hosts = allowed_hosts

    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Any:
        try:
            _validate_source_url(newurl, self.allowed_hosts)
        except ProviderError:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _validate_source_url(value: str, allowed_hosts: set[str]) -> urllib.parse.SplitResult:
    try:
        parsed = urlsplit(value)
    except ValueError as error:
        raise ProviderError("Source URL is invalid.") from error
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.hostname.lower() not in allowed_hosts
        or parsed.username
        or parsed.password
        or not _allowed_port(parsed)
    ):
        raise ProviderError("Source URL is not on the provider's HTTPS host allowlist.")
    return parsed


def _fetch_with_url(
    value: str,
    *,
    allowed_hosts: set[str],
    referer: str | None = None,
    user_agent: str = USER_AGENT,
    max_bytes: int = MAX_RESPONSE_BYTES,
    timeout: float = 10.0,
    allow_redirects: bool = False,
) -> tuple[bytes, Any, str]:
    _validate_source_url(value, allowed_hosts)
    headers = {
        "Accept": "application/json,text/html,*/*",
        "User-Agent": user_agent,
    }
    if referer:
        headers["Referer"] = referer
    request = urllib.request.Request(value, headers=headers)
    redirect_handler = _AllowlistedRedirect(allowed_hosts) if allow_redirects else _NoRedirect()
    opener = urllib.request.build_opener(redirect_handler)
    try:
        with opener.open(request, timeout=timeout) as response:
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ProviderError("Provider response exceeded the configured size limit.")
            final_url = response.geturl() if hasattr(response, "geturl") else value
            return data, response.headers, final_url
    except urllib.error.HTTPError as error:
        if 300 <= error.code < 400:
            raise ProviderError("Provider redirect was rejected.") from error
        raise ProviderError(f"Provider returned HTTP {error.code}.") from error
    except urllib.error.URLError as error:
        raise ProviderError("Provider request failed.") from error
    except TimeoutError as error:
        raise ProviderError("Provider request timed out.") from error


def _fetch(
    value: str,
    *,
    allowed_hosts: set[str],
    referer: str | None = None,
    user_agent: str = USER_AGENT,
    max_bytes: int = MAX_RESPONSE_BYTES,
    timeout: float = 10.0,
    allow_redirects: bool = False,
) -> tuple[bytes, Any]:
    data, headers, _ = _fetch_with_url(
        value,
        allowed_hosts=allowed_hosts,
        referer=referer,
        user_agent=user_agent,
        max_bytes=max_bytes,
        timeout=timeout,
        allow_redirects=allow_redirects,
    )
    return data, headers


def _decode(data: bytes) -> str:
    return data.decode("utf-8-sig", errors="replace")


def _valid_hls_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not hostname
        or parsed.username
        or parsed.password
        or not _allowed_port(parsed)
        or not parsed.path.lower().endswith(".m3u8")
        or hostname == "localhost"
        or hostname.endswith((".localhost", ".local", ".internal", ".test", ".invalid", ".home", ".lan"))
    ):
        return None
    return urllib.parse.urlunsplit(parsed)


def _valid_sm_iptv_url(value: str, allowed_hosts: set[str]) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").lower()
        query_has_m3u8 = any(
            query_value.lower().endswith(".m3u8")
            for _, query_value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        )
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or host not in allowed_hosts
        or parsed.username
        or parsed.password
        or not _allowed_port(parsed)
        or not (
            parsed.path.lower().endswith(".m3u8")
            or query_has_m3u8
        )
    ):
        return None
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def _slug(name: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", name.lower())).strip("-")


def _channel_path(name: str, used: set[str]) -> str:
    base = _slug(name) or "channel"
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used.add(candidate)
    return f"/{candidate}/index.m3u8"


def _decode_attribute(value: str) -> str:
    return html.unescape(value).strip()


def _extract_aynaott_records(data: Any) -> list[dict[str, str]]:
    channels: list[dict[str, str]] = []
    seen: set[str] = set()

    def visit(value: Any, title: str = "Unknown") -> None:
        if isinstance(value, list):
            for item in value:
                visit(item, title)
            return
        if isinstance(value, dict):
            next_title = value.get("title") or value.get("name") or title
            if not isinstance(next_title, str):
                next_title = title
            for child in value.values():
                visit(child, next_title)
            return
        if not isinstance(value, str) or not re.search(r"\.m3u8(?:[?#]|$)", value, re.I):
            return
        url = _valid_hls_url(value)
        if not url or url in seen:
            return
        seen.add(url)
        channels.append({"name": title.strip()[:100] or "Unknown", "m3u8": url})

    visit(data)
    return channels


def scrape_aynaott(max_pages: int = 100) -> dict[str, Any]:
    channels: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    used_paths: set[str] = set()
    complete = False

    for page in range(1, max_pages + 1):
        query = urllib.parse.urlencode({"page": page, "per_page": 60, "sort": "newest"})
        endpoint = f"https://web.aynaott.com/api/v5/browse/live-tvs?{query}"
        body, _ = _fetch(endpoint, allowed_hosts={"web.aynaott.com"}, max_bytes=1024 * 1024, timeout=5)
        try:
            payload = json.loads(_decode(body))
        except json.JSONDecodeError as error:
            raise ProviderError(f"AynaOTT page {page} returned invalid JSON.") from error
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("records"), list)
            or not isinstance(payload.get("pagination"), dict)
            or not isinstance(payload["pagination"].get("has_more"), bool)
        ):
            raise ProviderError(f"AynaOTT page {page} has an unexpected response shape.")

        for item in _extract_aynaott_records(payload["records"]):
            if item["m3u8"] in seen_urls:
                continue
            seen_urls.add(item["m3u8"])
            channels.append({
                "name": item["name"],
                "path": _channel_path(item["name"], used_paths),
                "m3u8": item["m3u8"],
                "all_urls": [item["m3u8"]],
                "provider": "aynaott",
            })

        if not payload["pagination"]["has_more"]:
            complete = True
            break
        if not payload["records"]:
            raise IncompleteCatalogueError("AynaOTT returned an empty page while reporting more results.")

    if not complete:
        raise IncompleteCatalogueError(f"AynaOTT catalogue exceeded the {max_pages}-page safety limit.")
    return _result("aynaott", channels)


class _ItcnbdCardParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "div":
            return
        values = {key.lower(): value or "" for key, value in attrs}
        if "channel-card" not in values.get("class", "").split():
            return
        title = _decode_attribute(values.get("data-title", ""))
        raw_url = _decode_attribute(values.get("data-link", ""))
        try:
            parsed = urlsplit(raw_url)
        except ValueError:
            return
        host = (parsed.hostname or "").lower()
        if (
            not title
            or len(title) > 100
            or parsed.scheme != "https"
            or not re.fullmatch(r"s\d+\.itcnbd\.live", host)
            or parsed.username
            or parsed.password
            or not _allowed_port(parsed)
            or not parsed.path.lower().endswith(".m3u8")
        ):
            return
        clean_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        self.cards.append({"name": title, "m3u8": clean_url})


def scrape_itcnbd() -> dict[str, Any]:
    body, _ = _fetch("https://itcnbd.live/", allowed_hosts={"itcnbd.live"}, timeout=10)
    parser = _ItcnbdCardParser()
    parser.feed(_decode(body))
    channels: list[dict[str, Any]] = []
    seen: set[str] = set()
    used_paths: set[str] = set()
    for card in parser.cards:
        if card["m3u8"] in seen:
            continue
        seen.add(card["m3u8"])
        channels.append({
            "name": card["name"],
            "path": _channel_path(card["name"], used_paths),
            "m3u8": card["m3u8"],
            "all_urls": [card["m3u8"]],
            "provider": "itcnbd",
            "token_refresh": "on_playback",
        })
    if not channels:
        raise ProviderError("ITCNBD catalogue contained no valid channel cards.")
    return _result("itcnbd", channels)


def _parse_sm_iptv_playlist(
    content: str,
    allowed_hosts: set[str],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    lines = [line.strip() for line in content.lstrip("\ufeff").splitlines()]
    if not lines or next((line for line in lines if line), "") != "#EXTM3U":
        raise ProviderError("SM IPTV returned an invalid M3U playlist.")

    channels: list[dict[str, str]] = []
    failures: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    current: dict[str, str] | None = None

    def fail(name: str, reason: str) -> None:
        failures.append({"name": name or "Unknown channel", "reason": reason})

    for line_number, line in enumerate(lines, start=1):
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            if current is not None:
                fail(current["name"], "Missing stream URL after EXTINF.")
            metadata = line[len("#EXTINF:"):]
            quoted = False
            separator = None
            for index, character in enumerate(metadata):
                if character == '"':
                    quoted = not quoted
                elif character == "," and not quoted:
                    separator = index
                    break
            if separator is None:
                fail(f"Line {line_number}", "Malformed EXTINF entry.")
                current = None
                continue
            attributes_text = metadata[:separator]
            display_name = metadata[separator + 1:].strip()
            attributes = {
                key.lower(): _decode_attribute(value)
                for key, value in re.findall(
                    r'([a-z0-9_-]+)="([^"]*)"',
                    attributes_text,
                    re.I,
                )
            }
            name = attributes.get("tvg-name") or display_name
            if not name or len(name) > 100:
                fail(name or f"Line {line_number}", "Channel name is empty or too long.")
                current = None
                continue
            current = {
                "name": name,
                "tvg_id": attributes.get("tvg-id", ""),
            }
            continue

        if line.startswith("#") or current is None:
            continue
        stream_url = _valid_sm_iptv_url(line, allowed_hosts)
        if not stream_url:
            fail(current["name"], "Stream URL is invalid or its host is not approved.")
        elif stream_url not in seen_urls:
            channel = {
                "name": current["name"],
                "m3u8": stream_url,
            }
            if current["tvg_id"]:
                channel["tvg_id"] = current["tvg_id"]
            channels.append(channel)
            seen_urls.add(stream_url)
        current = None

    if current is not None:
        fail(current["name"], "Missing stream URL after EXTINF.")
    if not channels:
        raise ProviderError("SM IPTV playlist contained no valid channels.")
    return channels, failures


def scrape_sm_iptv() -> dict[str, Any]:
    body, _ = _fetch(
        SM_IPTV_M3U_URL,
        allowed_hosts={"raw.githubusercontent.com"},
        referer="https://github.com/sm-monirulislam/SM-IPTV/",
        max_bytes=MAX_PLAYLIST_BYTES,
        timeout=15,
    )
    channels, failures = _parse_sm_iptv_playlist(_decode(body), SM_IPTV_STREAM_HOSTS)
    used_paths: set[str] = set()
    for channel in channels:
        channel.update({
            "path": _channel_path(channel["name"], used_paths),
            "all_urls": [channel["m3u8"]],
            "provider": "sm_iptv",
        })
    return {
        **_result("sm_iptv", channels, failures=failures, complete=not failures),
        "source_url": SM_IPTV_M3U_URL,
    }


def _jagobd_channel_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() != "www.jagobd.com"
        or parsed.username
        or parsed.password
        or not _allowed_port(parsed)
        or parsed.path == "/"
    ):
        return None
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def _jagobd_playlist_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if (
        parsed.scheme != "https"
        or host not in {"static.jagobd.com.bd", "app24.jagobd.com.bd"}
        or parsed.username
        or parsed.password
        or not _allowed_port(parsed)
        or not re.fullmatch(
            r"/(?:[a-z0-9_-]{1,200}/)?[a-z0-9_-]{1,100}\.stream/playlist\.m3u8",
            parsed.path,
            re.I,
        )
        or set(query) - {"wmsAuthSign"}
        or len(query.get("wmsAuthSign", [])) > 1
    ):
        return None
    return urlunsplit(("https", "app24.jagobd.com.bd", parsed.path, parsed.query, ""))


def _decode_js_array(value: str) -> str:
    pieces = re.findall(r'"((?:\\.|[^"\\])*)"', value)
    try:
        return "".join(json.loads(f'"{piece}"') for piece in pieces)
    except json.JSONDecodeError as error:
        raise ProviderError("Jagobd player contains an invalid encoded URL.") from error


def _extract_jagobd_playlist(embed_html: str) -> str | None:
    scripts = re.findall(r"<script\b[^>]*>([\s\S]*?)</script\s*>", embed_html, re.I)
    player_script = next((script for script in scripts if re.search(r"player\.src\s*\(", script)), None)
    if not player_script:
        return None
    builders = re.findall(r"function\s+[\w$]+\s*\(\)\s*\{([^}]*)\}", player_script)
    for builder in builders:
        expression = re.search(
            r'return\s*\(\s*(\[[\s\S]*?\])\.join\(""\)\s*\+\s*([\w$]+)\.join\(""\)\s*\+\s*document\.getElementById\("([\w$]+)"\)\.innerHTML\s*\)',
            builder,
        )
        if not expression:
            continue
        variable_name = re.escape(expression.group(2))
        variable = re.search(rf"(?:var\s+)?{variable_name}\s*=\s*(\[[^;]*\])", player_script)
        if not variable:
            continue
        element_id = re.escape(expression.group(3))
        element = re.search(
            rf"<([a-z][\w:-]*)\b(?=[^>]*\bid=[\"']{element_id}[\"'])[^>]*>([\s\S]*?)</\1\s*>",
            embed_html,
            re.I,
        )
        raw_url = _decode_js_array(expression.group(1))
        raw_url += _decode_js_array(variable.group(1))
        raw_url += html.unescape(element.group(2) if element else "")
        playlist = _jagobd_playlist_url(raw_url)
        if playlist:
            return playlist
    return None


def _validate_jagobd_playlist(url: str, referer: str) -> None:
    body, _ = _fetch(
        url,
        allowed_hosts={"app24.jagobd.com.bd", "static.jagobd.com.bd"},
        referer=referer,
        user_agent=JAGO_USER_AGENT,
        max_bytes=MAX_PLAYLIST_BYTES,
        timeout=7,
    )
    lines = [line.strip() for line in _decode(body).lstrip("\ufeff").splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U" or not any(not line.startswith("#") for line in lines):
        raise ProviderError("Jagobd returned an invalid HLS playlist.")
    resources: list[str] = []
    for line in lines:
        if line.startswith("#"):
            resources.extend(re.findall(r'\bURI="([^"]+)"', line))
        else:
            resources.append(line)
    for resource in resources:
        resolved = urlsplit(urljoin(url, resource))
        try:
            unsupported = (
                resolved.scheme != "https"
                or (resolved.hostname or "").lower() not in {"static.jagobd.com.bd", "app24.jagobd.com.bd"}
                or resolved.username
                or resolved.password
                or not _allowed_port(resolved)
            )
        except ValueError:
            unsupported = True
        if unsupported:
            raise ProviderError("Jagobd playlist references an unsupported resource host.")


def _scrape_jagobd_channel(channel: dict[str, str]) -> dict[str, Any]:
    page_url = channel["url"]
    page_body, _ = _fetch(
        page_url,
        allowed_hosts={"www.jagobd.com"},
        user_agent=JAGO_USER_AGENT,
        max_bytes=2 * 1024 * 1024,
        timeout=7,
    )
    page_html = _decode(page_body)
    iframe_url = None
    for raw_src in re.findall(r"<iframe\b[^>]*\bsrc=[\"']([^\"']+)[\"'][^>]*>", page_html, re.I):
        candidate = urlsplit(urljoin(page_url, html.unescape(raw_src)))
        query = urllib.parse.parse_qs(candidate.query)
        if (
            candidate.scheme == "https"
            and (candidate.hostname or "").lower() == "tvz.jagobd.com"
            and candidate.path == "/embed.php"
            and re.fullmatch(r"[a-z0-9_-]{1,100}", (query.get("u") or [""])[0], re.I)
        ):
            iframe_url = urlunsplit(candidate)
            break
    if not iframe_url:
        raise ProviderError("Jagobd channel page has no supported player embed.")
    embed_body, _ = _fetch(
        iframe_url,
        allowed_hosts={"tvz.jagobd.com"},
        referer=page_url,
        user_agent=JAGO_USER_AGENT,
        max_bytes=2 * 1024 * 1024,
        timeout=7,
    )
    playlist = _extract_jagobd_playlist(_decode(embed_body))
    if not playlist:
        raise ProviderError("Jagobd embed uses an unsupported player format.")
    _validate_jagobd_playlist(playlist, "https://tvz.jagobd.com/")
    return {
        "name": channel["name"],
        "page_url": page_url,
        "m3u8": playlist,
        "all_urls": [playlist],
        "provider": "jagobd",
    }


def scrape_jagobd(
    max_pages: int = 100,
    *,
    on_page: Callable[[dict[str, Any], int, int | None], None] | None = None,
) -> dict[str, Any]:
    category_url = "https://www.jagobd.com/wp-json/wp/v2/categories?" + urllib.parse.urlencode({
        "slug": "bangla-channel",
        "_fields": "id,slug",
    })
    category_body, _ = _fetch(
        category_url,
        allowed_hosts={"www.jagobd.com"},
        user_agent=JAGO_USER_AGENT,
        timeout=7,
    )
    try:
        categories = json.loads(_decode(category_body))
    except json.JSONDecodeError as error:
        raise ProviderError("Jagobd returned invalid category JSON.") from error
    category = next(
        (item for item in categories if isinstance(item, dict) and item.get("slug") == "bangla-channel"),
        None,
    ) if isinstance(categories, list) else None
    category_id = category.get("id") if category else None
    if not isinstance(category_id, int):
        raise ProviderError("Jagobd Bangla Channel category was not found.")

    channels: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    seen_pages: set[str] = set()
    total_pages: int | None = None
    pages_processed = 0
    pagination_complete = False
    for page in range(1, max_pages + 1):
        query = urllib.parse.urlencode({
            "categories": category_id,
            "per_page": JAGO_PAGE_SIZE,
            "_fields": "id,link,title",
            "page": page,
        })
        endpoint = f"https://www.jagobd.com/wp-json/wp/v2/posts?{query}"
        try:
            body, headers = _fetch(
                endpoint,
                allowed_hosts={"www.jagobd.com"},
                user_agent=JAGO_USER_AGENT,
                timeout=7,
            )
            posts = json.loads(_decode(body))
            if not isinstance(posts, list):
                raise ProviderError(f"Jagobd post page {page} has an unexpected response shape.")
        except json.JSONDecodeError as error:
            page_error = ProviderError(f"Jagobd post page {page} returned invalid JSON.")
            if page == 1:
                raise page_error from error
            failures.append({"name": f"Page {page}", "reason": str(page_error)})
            break
        except ProviderError as error:
            if page == 1:
                raise
            failures.append({"name": f"Page {page}", "reason": str(error)})
            break

        raw_total_pages = headers.get("X-WP-TotalPages")
        if raw_total_pages and raw_total_pages.isdigit():
            reported_pages = int(raw_total_pages)
            if reported_pages > 0:
                total_pages = reported_pages

        page_items: list[dict[str, str]] = []
        for post in posts:
            if not isinstance(post, dict):
                continue
            raw_link = post.get("link")
            title = post.get("title")
            rendered = title.get("rendered") if isinstance(title, dict) else None
            page_url = _jagobd_channel_url(raw_link) if isinstance(raw_link, str) else None
            name = html.unescape(re.sub(r"<[^>]*>", "", rendered)).strip() if isinstance(rendered, str) else ""
            if page_url and name and len(name) <= 100 and page_url not in seen_pages:
                seen_pages.add(page_url)
                page_items.append({"name": name, "url": page_url})
        if page == 1 and not page_items:
            raise ProviderError("Jagobd returned no channel pages.")

        page_channels: list[dict[str, Any]] = []
        page_failures: list[dict[str, str]] = []
        with ThreadPoolExecutor(max_workers=JAGO_CHANNEL_WORKERS) as executor:
            futures = [executor.submit(_scrape_jagobd_channel, item) for item in page_items]
            for item, future in zip(page_items, futures):
                try:
                    page_channels.append(future.result())
                except ProviderError as error:
                    page_failures.append({"name": item["name"], "reason": str(error)})
        channels.extend(page_channels)
        failures.extend(page_failures)
        channels = _deduplicate_channels(channels)
        pages_processed = page

        pagination_complete = (
            page >= total_pages if total_pages is not None else len(posts) < JAGO_PAGE_SIZE
        )
        if not pagination_complete and page == max_pages:
            failures.append({
                "name": f"Page {page}",
                "reason": f"Jagobd catalogue exceeded the {max_pages}-page safety limit.",
            })

        snapshot = _result(
            "jagobd",
            list(channels),
            failures=list(failures),
            complete=pagination_complete and not failures,
        )
        snapshot.update({
            "pages_processed": pages_processed,
            "total_pages": total_pages,
            "page_channel_count": len(page_channels),
        })
        if on_page is not None:
            on_page(snapshot, page, total_pages)
        if pagination_complete or page == max_pages:
            break

    result = _result("jagobd", channels, failures=failures, complete=pagination_complete and not failures)
    result.update({
        "pages_processed": pages_processed,
        "total_pages": total_pages,
    })
    return result


def _deduplicate_channels(channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    used_paths: set[str] = set()
    for channel in channels:
        url = channel.get("m3u8")
        if not isinstance(url, str) or url in seen:
            continue
        seen.add(url)
        item = dict(channel)
        item["path"] = _channel_path(str(item.get("name") or "Channel"), used_paths)
        result.append(item)
    return result


def _result(
    provider: str,
    channels: list[dict[str, Any]],
    *,
    failures: list[dict[str, str]] | None = None,
    complete: bool = True,
) -> dict[str, Any]:
    return {
        "provider": provider,
        "complete": complete,
        "channel_count": len(channels),
        "failure_count": len(failures or []),
        "channels": channels,
        "failures": failures or [],
    }
