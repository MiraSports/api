from __future__ import annotations

import json
import os
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


MERGED_PROVIDERS = ("aynaott", "jagobd", "sm_iptv")
CHANNEL_ALIAS_FILE = Path(__file__).with_name("channel_aliases.json")


class CatalogueSafetyError(RuntimeError):
    """Raised when a saved catalogue cannot be safely compared before replacement."""


def load_jagobd_catalogue(output_dir: Path) -> dict[str, Any] | None:
    path = output_dir / "jagobd.json"
    if not path.is_file():
        return None
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise CatalogueSafetyError("Existing Jagobd JSON is unreadable; it was not replaced.") from error
    channels = previous.get("channels") if isinstance(previous, dict) else None
    if not isinstance(channels, list) or any(not isinstance(channel, dict) for channel in channels):
        raise CatalogueSafetyError("Existing Jagobd JSON has an invalid channel list; it was not replaced.")
    return previous


def previous_jagobd_channel_count(output_dir: Path, new_channel_count: int) -> int | None:
    previous = load_jagobd_catalogue(output_dir)
    if previous is None:
        return None
    previous_count = len(previous["channels"])
    if previous_count >= 10 and new_channel_count < previous_count // 2:
        return previous_count
    return None


def save_provider_json(output_dir: Path, provider: str, result: dict[str, Any]) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    document = {
        **result,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
    }
    destination = output_dir / f"{provider}.json"
    temporary = output_dir / f".{provider}.json.tmp"
    serialized = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    try:
        temporary.write_text(serialized, encoding="utf-8")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def _channel_identity(name: str) -> str:
    normalized = unicodedata.normalize("NFKC", name).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _load_channel_aliases() -> dict[str, dict[str, Any]]:
    try:
        records = json.loads(CHANNEL_ALIAS_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise CatalogueSafetyError("Channel alias registry is unreadable; merged catalogue was not replaced.") from error
    if not isinstance(records, list):
        raise CatalogueSafetyError("Channel alias registry has an invalid shape; merged catalogue was not replaced.")

    aliases: dict[str, dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict):
            raise CatalogueSafetyError("Channel alias registry contains an invalid entry.")
        canonical = record.get("canonical")
        names = record.get("aliases")
        evidence = record.get("evidence")
        if (
            not isinstance(canonical, str)
            or not canonical.strip()
            or not isinstance(names, list)
            or not isinstance(evidence, list)
            or any(not isinstance(item, str) or not item.startswith("https://") for item in evidence)
        ):
            raise CatalogueSafetyError("Channel alias registry contains an incomplete entry.")
        definition = {
            "canonical": canonical.strip(),
            "aliases": [canonical.strip(), *names],
            "evidence": evidence,
            "quality_variants": record.get("quality_variants", False),
        }
        if not isinstance(definition["quality_variants"], bool):
            raise CatalogueSafetyError("Channel alias registry has an invalid quality-variant setting.")
        for name in definition["aliases"]:
            if not isinstance(name, str) or not _channel_identity(name):
                raise CatalogueSafetyError("Channel alias registry contains an invalid alias.")
            identity = _channel_identity(name)
            existing = aliases.get(identity)
            if existing is not None and existing["canonical"] != definition["canonical"]:
                raise CatalogueSafetyError("Channel alias registry maps one name to multiple channels.")
            aliases[identity] = {**definition, "matched_alias": name.strip()}
    return aliases


def build_merged_catalogue(output_dir: Path) -> Path:
    channel_aliases = _load_channel_aliases()
    source_catalogues: list[dict[str, Any]] = []
    grouped_channels: dict[str, dict[str, Any]] = {}
    source_count = 0
    failure_count = 0
    all_sources_complete = True

    for provider in MERGED_PROVIDERS:
        path = output_dir / f"{provider}.json"
        if not path.is_file():
            source_catalogues.append({
                "provider": provider,
                "exists": False,
                "complete": False,
                "channel_count": 0,
                "failure_count": 0,
                "scraped_at": None,
            })
            all_sources_complete = False
            continue
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise CatalogueSafetyError(
                f"Existing {provider} JSON is unreadable; merged catalogue was not replaced."
            ) from error
        channels = document.get("channels") if isinstance(document, dict) else None
        if not isinstance(channels, list) or any(not isinstance(channel, dict) for channel in channels):
            raise CatalogueSafetyError(
                f"Existing {provider} JSON has an invalid channel list; merged catalogue was not replaced."
            )

        provider_complete = document.get("complete") is True
        provider_failures = document.get("failure_count", 0)
        if not isinstance(provider_failures, int) or provider_failures < 0:
            provider_failures = 0
        invalid_channel_count = 0
        source_catalogues.append({
            "provider": provider,
            "exists": True,
            "complete": provider_complete,
            "channel_count": len(channels),
            "failure_count": provider_failures,
            "scraped_at": document.get("scraped_at"),
        })
        failure_count += provider_failures
        all_sources_complete = all_sources_complete and provider_complete

        for channel in channels:
            name = channel.get("name")
            url = channel.get("m3u8")
            identity = _channel_identity(name) if isinstance(name, str) else ""
            if not identity or not isinstance(url, str) or not url:
                invalid_channel_count += 1
                continue
            alias_record = channel_aliases.get(identity)
            group_identity = _channel_identity(alias_record["canonical"]) if alias_record else identity
            canonical_name = alias_record["canonical"] if alias_record else name.strip()
            source_name = alias_record["matched_alias"] if alias_record else name.strip()
            group = grouped_channels.setdefault(group_identity, {
                "key": group_identity,
                "name": canonical_name,
                "sources": [],
                "_seen_sources": set(),
                "_aliases": set(),
                "_identity_evidence": set(),
            })
            if source_name != group["name"]:
                group["_aliases"].add(source_name)
            if alias_record:
                group["_identity_evidence"].update(alias_record["evidence"])
            variant_match = (
                re.search(r"\b(HD|SD|FHD|UHD|4K)$", source_name, re.IGNORECASE)
                if alias_record and alias_record["quality_variants"]
                else None
            )
            variant = variant_match.group(1).upper() if variant_match else None
            source_identity = (provider, url, variant)
            if source_identity in group["_seen_sources"]:
                continue
            group["_seen_sources"].add(source_identity)
            source: dict[str, Any] = {
                "provider": provider,
                "channel_name": source_name,
                "url": url,
            }
            if variant:
                source["variant"] = variant
            for source_field, output_field in (
                ("path", "channel_path"),
                ("page_url", "page_url"),
                ("tvg_id", "tvg_id"),
            ):
                value = channel.get(source_field)
                if isinstance(value, str) and value:
                    source[output_field] = value
            group["sources"].append(source)
            source_count += 1

        if invalid_channel_count:
            source_catalogues[-1]["invalid_channel_count"] = invalid_channel_count
            failure_count += invalid_channel_count
            all_sources_complete = False

    channels = []
    for group in grouped_channels.values():
        channel = {
            "key": group["key"],
            "name": group["name"],
            "path": f"/{group['key']}/index.m3u8",
            "providers": list(dict.fromkeys(source["provider"] for source in group["sources"])),
            "sources": group["sources"],
        }
        if group["_aliases"]:
            channel["aliases"] = sorted(group["_aliases"], key=str.casefold)
        if group["_identity_evidence"]:
            channel["identity_evidence"] = sorted(group["_identity_evidence"])
        channels.append(channel)
    channels.sort(key=lambda channel: (channel["name"].casefold(), channel["key"]))
    document = {
        "provider": "merged",
        "schema_version": 1,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "complete": all_sources_complete,
        "channel_count": len(channels),
        "source_count": source_count,
        "failure_count": failure_count,
        "source_catalogues": source_catalogues,
        "channels": channels,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / "merged_channels.json"
    temporary = output_dir / ".merged_channels.json.tmp"
    serialized = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    try:
        temporary.write_text(serialized, encoding="utf-8")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination
