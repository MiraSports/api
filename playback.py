from __future__ import annotations

import ipaddress
import json
import re
import urllib.parse
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from .providers import ProviderError, USER_AGENT, _decode, _fetch, _fetch_with_url


class PlaybackError(RuntimeError):
    """Raised when an upstream media URL cannot be safely redirected."""


DEFAULT_MEDIA_PLAYLIST_BANDWIDTH = 4_000_000


def allowed_hosts_for_channel(channel: dict[str, Any]) -> set[str]:
    provider = str(channel.get("provider", "")).lower()
    if provider == "jagobd":
        return {"app24.jagobd.com.bd", "static.jagobd.com.bd"}

    urls = [channel.get("m3u8"), *(channel.get("all_urls") or [])]
    hosts: set[str] = set()
    for value in urls:
        if not isinstance(value, str):
            continue
        try:
            parsed = urlsplit(value)
        except ValueError:
            continue
        host = (parsed.hostname or "").lower()
        if provider == "itcnbd" and re.fullmatch(r"s\d+\.itcnbd\.live", host):
            hosts.add(host)
        elif provider != "itcnbd" and parsed.scheme == "https" and host:
            hosts.add(host)
    if not hosts:
        raise PlaybackError("Channel has no approved upstream host.")
    return hosts


def validate_upstream_url(value: str, allowed_hosts: set[str]) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise PlaybackError("Upstream media URL is invalid.")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise PlaybackError("Upstream media URL is invalid.") from error
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not host
        or host not in allowed_hosts
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or host in {"localhost"}
        or host.endswith((".localhost", ".local", ".internal", ".test", ".invalid", ".home", ".lan"))
    ):
        raise PlaybackError("Upstream media host is not allowed.")
    try:
        if not ipaddress.ip_address(host).is_global:
            raise PlaybackError("Private IP addresses are not allowed as media sources.")
    except ValueError:
        pass
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def probe_hls_playlist(
    value: str,
    allowed_hosts: set[str],
    referer: str | None = None,
) -> None:
    target = validate_upstream_url(value, allowed_hosts)
    try:
        body, _ = _fetch(
            target,
            allowed_hosts=allowed_hosts,
            referer=referer,
            user_agent=USER_AGENT,
            max_bytes=256 * 1024,
            timeout=2.5,
            allow_redirects=True,
        )
    except ProviderError as error:
        raise PlaybackError("Upstream HLS playlist is unavailable.") from error
    if not _decode(body).lstrip().startswith("#EXTM3U"):
        raise PlaybackError("Upstream did not return a valid HLS playlist.")


def fetch_hls_manifest(
    value: str,
    allowed_hosts: set[str],
    referer: str | None = None,
) -> tuple[str, str]:
    target = validate_upstream_url(value, allowed_hosts)
    try:
        body, _, final_url = _fetch_with_url(
            target,
            allowed_hosts=allowed_hosts,
            referer=referer,
            user_agent=USER_AGENT,
            max_bytes=256 * 1024,
            timeout=2.5,
            allow_redirects=True,
        )
    except ProviderError as error:
        raise PlaybackError("Upstream HLS playlist is unavailable.") from error
    content = _decode(body)
    if not content.lstrip().startswith("#EXTM3U"):
        raise PlaybackError("Upstream did not return a valid HLS playlist.")
    return content, final_url


def _parse_hls_attributes(value: str) -> dict[str, str]:
    parts: list[str] = []
    start = 0
    quoted = False
    for index, character in enumerate(value):
        if character == '"':
            quoted = not quoted
        elif character == "," and not quoted:
            parts.append(value[start:index])
            start = index + 1
    parts.append(value[start:])

    attributes: dict[str, str] = {}
    for part in parts:
        key, separator, raw_value = part.partition("=")
        key = key.strip()
        raw_value = raw_value.strip()
        if not separator or not key or key in attributes:
            raise PlaybackError("Upstream HLS variant attributes are invalid.")
        if raw_value.startswith('"') and raw_value.endswith('"'):
            raw_value = raw_value[1:-1]
        attributes[key] = raw_value
    return attributes


def parse_hls_variants(
    content: str,
    base_url: str,
    allowed_hosts: set[str],
) -> tuple[int, bool, list[tuple[str, str]]]:
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    version = 3
    for line in lines:
        if line.startswith("#EXT-X-VERSION:"):
            try:
                version = max(version, int(line.partition(":")[2]))
            except ValueError as error:
                raise PlaybackError("Upstream HLS version is invalid.") from error

    variants: list[tuple[str, str]] = []
    required_version = version
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        attributes = _parse_hls_attributes(line.partition(":")[2])
        bandwidth = attributes.get("BANDWIDTH", "")
        if not bandwidth.isdecimal() or int(bandwidth) < 1:
            raise PlaybackError("Upstream HLS variant bandwidth is invalid.")
        if any(
            attributes.get(group, "NONE") != "NONE"
            for group in ("AUDIO", "VIDEO", "SUBTITLES", "CLOSED-CAPTIONS")
        ):
            raise PlaybackError("Upstream HLS variant uses media groups that cannot be combined.")

        uri = None
        for candidate in lines[index + 1:]:
            if candidate.startswith("#EXT-X-STREAM-INF:"):
                break
            if not candidate.startswith("#"):
                uri = candidate
                break
        if uri is None:
            raise PlaybackError("Upstream HLS variant has no playlist URL.")
        variant_url = validate_upstream_url(urljoin(base_url, uri), allowed_hosts)
        variants.append((line, variant_url))
        if any(
            name in attributes
            for name in ("AVERAGE-BANDWIDTH", "FRAME-RATE", "HDCP-LEVEL", "VIDEO-RANGE")
        ):
            required_version = max(required_version, 4)
        if "VIDEO-RANGE" in attributes:
            required_version = max(required_version, 7)

    if not variants and any(line.startswith("#EXTINF:") for line in lines):
        media_url = validate_upstream_url(base_url, allowed_hosts)
        variants.append((
            f"#EXT-X-STREAM-INF:BANDWIDTH={DEFAULT_MEDIA_PLAYLIST_BANDWIDTH}",
            media_url,
        ))

    if not variants:
        raise PlaybackError("Upstream HLS master contains no usable variants.")
    return required_version, "#EXT-X-INDEPENDENT-SEGMENTS" in lines, variants


def refresh_itcnbd_url(value: str, allowed_hosts: set[str]) -> str:
    target = validate_upstream_url(value, allowed_hosts)
    parsed = urlsplit(target)
    if not re.fullmatch(r"s\d+\.itcnbd\.live", (parsed.hostname or "").lower()):
        raise PlaybackError("ITCNBD source host is invalid.")
    clean_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    endpoint = "https://itcnbd.live/api/stream-url?" + urllib.parse.urlencode({"url": clean_url})
    try:
        body, _ = _fetch(
            endpoint,
            allowed_hosts={"itcnbd.live"},
            referer="https://itcnbd.live/",
            user_agent=USER_AGENT,
            max_bytes=16 * 1024,
            timeout=4,
        )
        data = json.loads(_decode(body))
    except ProviderError as error:
        raise PlaybackError(f"ITCNBD token refresh failed: {error}") from error
    except json.JSONDecodeError as error:
        raise PlaybackError("ITCNBD token refresh returned invalid JSON.") from error
    refreshed_value = data.get("url") if isinstance(data, dict) else None
    if not isinstance(refreshed_value, str):
        raise PlaybackError("ITCNBD token refresh did not return a URL.")
    refreshed = validate_upstream_url(refreshed_value, allowed_hosts)
    refreshed_parts = urlsplit(refreshed)
    if refreshed_parts.hostname != parsed.hostname or refreshed_parts.path != parsed.path:
        raise PlaybackError("ITCNBD token refresh returned a different stream.")

    refreshed_query = urllib.parse.parse_qsl(refreshed_parts.query, keep_blank_values=True)
    target_query = [
        (name, value)
        for name, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if name.lower() != "token"
    ]
    refreshed_names = {name for name, _ in refreshed_query}
    merged_query = refreshed_query + [
        (name, value) for name, value in target_query if name not in refreshed_names
    ]
    return urlunsplit((
        refreshed_parts.scheme,
        refreshed_parts.netloc,
        refreshed_parts.path,
        urllib.parse.urlencode(merged_query),
        "",
    ))
