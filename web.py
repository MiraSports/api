from __future__ import annotations

import asyncio
import copy
import hmac
import json
import logging
import os
import re
import secrets
import threading
from contextlib import asynccontextmanager
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .cli import PROVIDERS
from .playback import (
    PlaybackError,
    allowed_hosts_for_channel,
    fetch_hls_manifest,
    parse_hls_variants,
    refresh_itcnbd_url,
    validate_upstream_url,
)
from .providers import ProviderError, _scrape_jagobd_channel
from .storage import (
    MERGED_PROVIDERS,
    CatalogueSafetyError,
    build_merged_catalogue,
    load_jagobd_catalogue,
    save_provider_json,
)


LOGGER = logging.getLogger("stream_control.web")
PACKAGE_DIR = Path(__file__).resolve().parent
STATIC_DIR = PACKAGE_DIR / "web"
PROVIDER_NAMES = tuple(PROVIDERS)
SCRAPE_INTERVAL_SECONDS = 30 * 60
SCHEDULED_SCRAPE_MAX_PAGES = 100
security = HTTPBasic(auto_error=False)


class ScrapeRequest(BaseModel):
    provider: Literal["all", "aynaott", "jagobd", "itcnbd", "sm_iptv"] = "all"
    max_pages: int = Field(default=100, ge=1, le=1000)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _merge_jagobd_channels(
    previous_channels: list[dict[str, Any]],
    current_channels: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    channels_by_key: dict[str, dict[str, Any]] = {}
    for channel in [*previous_channels, *current_channels]:
        name = channel.get("name")
        page_url = channel.get("page_url")
        identity = name.strip().casefold() if isinstance(name, str) else ""
        if not identity and isinstance(page_url, str):
            identity = page_url.casefold()
        if identity:
            channels_by_key[identity] = channel
    return list(channels_by_key.values())


def _configured_remote_origins(values: str | None) -> set[str]:
    origins: set[str] = set()
    if not values:
        return origins
    for value in values.split(","):
        candidate = value.strip()
        if not candidate:
            continue
        try:
            parsed = urlsplit(candidate)
            valid = (
                parsed.scheme == "https"
                and bool(parsed.hostname)
                and "*" not in parsed.hostname
                and not parsed.username
                and not parsed.password
                and parsed.path in {"", "/"}
                and not parsed.query
                and not parsed.fragment
                and parsed.port in (None, 443)
                and parsed.netloc.lower() == (parsed.hostname or "").lower()
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(
                "STREAM_CONTROL_ALLOWED_ORIGINS must contain exact HTTPS origins without paths or wildcards."
            )
        origins.add(f"https://{parsed.hostname.lower()}")
    return origins


def _is_cloudflare_https_request(request: Request) -> bool:
    return (
        bool(request.headers.get("cf-ray"))
        and request.headers.get("x-forwarded-proto", "").lower() == "https"
        and request.url.scheme == "https"
    )


def _compact_channel_slug(value: str) -> str:
    return "".join(
        character for character in value.casefold()
        if character.isascii() and character.isalnum()
    )


def create_app(
    *,
    data_dir: Path | None = None,
    port: int | None = None,
    admin_password: str | None = None,
    allowed_origins: set[str] | None = None,
) -> FastAPI:
    resolved_data_dir = data_dir or Path(
        os.environ.get("STREAM_CONTROL_DATA_DIR", str(PACKAGE_DIR.parent / "data"))
    )
    server_port = port or int(os.environ.get("STREAM_CONTROL_PORT", "5173"))
    password_file = resolved_data_dir / ".admin-password"
    local_origins = {
        f"http://127.0.0.1:{server_port}",
        f"http://localhost:{server_port}",
    }
    configured_origins = (
        allowed_origins
        if allowed_origins is not None
        else _configured_remote_origins(os.environ.get("STREAM_CONTROL_ALLOWED_ORIGINS"))
    )
    railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if railway_domain:
        configured_origins = configured_origins | _configured_remote_origins(
            f"https://{railway_domain}"
        )
    permitted_origins = local_origins | configured_origins
    permitted_hosts = {origin.split("://", 1)[1] for origin in permitted_origins}
    state_lock = threading.RLock()
    csrf_token = secrets.token_urlsafe(32)
    state: dict[str, Any] = {
        "password": None,
        "jobs": {},
        "active_job": None,
        "executor": ThreadPoolExecutor(max_workers=1, thread_name_prefix="stream-control"),
    }

    def initialize_password() -> tuple[str, bool]:
        configured_password = admin_password or os.environ.get("STREAM_CONTROL_PASSWORD")
        if configured_password is not None:
            if not configured_password:
                raise RuntimeError("STREAM_CONTROL_PASSWORD must not be empty.")
            return configured_password, False
        if password_file.exists():
            saved_password = password_file.read_text(encoding="utf-8").strip()
            if not saved_password:
                raise RuntimeError(f"Admin password file is invalid: {password_file}")
            return saved_password, False
        generated_password = secrets.token_urlsafe(32)
        resolved_data_dir.mkdir(parents=True, exist_ok=True)
        password_file.write_text(generated_password + "\n", encoding="utf-8")
        try:
            os.chmod(password_file, 0o600)
        except OSError:
            LOGGER.warning("Could not restrict permissions on the admin password file.")
        return generated_password, True

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        password, generated = initialize_password()
        state["password"] = password
        if generated:
            LOGGER.warning("Generated one-time dashboard password for admin: %s", password)
        LOGGER.info("Dashboard username: admin")
        LOGGER.info("Dashboard password file: %s", password_file)
        scheduler_task = asyncio.create_task(scheduled_scrape_loop())
        LOGGER.info("Automatic channel collection is scheduled every 30 minutes.")
        try:
            yield
        finally:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass
            state["executor"].shutdown(wait=False, cancel_futures=True)

    app = FastAPI(
        title="Stream Control",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.middleware("http")
    async def local_host_guard(request: Request, call_next):
        host = request.headers.get("host", "").lower()
        request_origin = f"{request.url.scheme}://{host}"
        locally_allowed = host in permitted_hosts and request_origin in permitted_origins
        tunnel_allowed = _is_cloudflare_https_request(request)
        health_check = request.method == "GET" and request.url.path == "/healthz"
        if not locally_allowed and not tunnel_allowed and not health_check:
            return PlainTextResponse("Local dashboard requests only.", status_code=400)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    @app.get("/healthz", response_class=PlainTextResponse)
    async def health_check():
        return PlainTextResponse("ok")

    def require_admin(
        credentials: HTTPBasicCredentials | None = Depends(security),
    ) -> str:
        expected_password = state["password"]
        username_ok = bool(
            credentials and hmac.compare_digest(credentials.username, "admin")
        )
        password_ok = bool(
            credentials
            and expected_password
            and hmac.compare_digest(credentials.password, expected_password)
        )
        if not username_ok or not password_ok:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Admin authentication required.",
                headers={"WWW-Authenticate": "Basic"},
            )
        return "admin"

    def require_csrf(
        request: Request,
        x_csrf_token: str | None = Header(default=None),
    ) -> None:
        origin = request.headers.get("origin", "")
        host = request.headers.get("host", "").lower()
        request_origin = f"{request.url.scheme}://{host}"
        if (
            origin != request_origin
            or origin not in permitted_origins and not _is_cloudflare_https_request(request)
            or not x_csrf_token
            or not hmac.compare_digest(x_csrf_token, csrf_token)
        ):
            raise HTTPException(status_code=403, detail="Invalid request origin or CSRF token.")

    def provider_file(provider: str) -> Path:
        if provider not in PROVIDER_NAMES:
            raise HTTPException(status_code=404, detail="Unknown provider.")
        return resolved_data_dir / f"{provider}.json"

    def saved_catalogue_file(provider: str) -> Path:
        if provider == "merged":
            return resolved_data_dir / "merged_channels.json"
        return provider_file(provider)

    def channel_for_slug(channel_slug: str, provider_hint: str | None) -> dict[str, Any]:
        if provider_hint is not None and provider_hint not in PROVIDER_NAMES:
            raise HTTPException(status_code=400, detail="Unknown provider selector.")
        matches: list[dict[str, Any]] = []
        for provider in PROVIDER_NAMES:
            if provider_hint and provider != provider_hint:
                continue
            path = provider_file(provider)
            if not path.is_file():
                continue
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                raise HTTPException(
                    status_code=500,
                    detail=f"Could not read the saved {provider} catalogue.",
                ) from error
            channels = document.get("channels") if isinstance(document, dict) else None
            if not isinstance(channels, list):
                raise HTTPException(status_code=500, detail=f"The saved {provider} catalogue is invalid.")
            for channel in channels:
                if not isinstance(channel, dict) or channel.get("enabled") is False:
                    continue
                stored_path = channel.get("path")
                aliases: set[str] = set()
                if isinstance(stored_path, str):
                    try:
                        parts = [part for part in urlsplit(stored_path).path.split("/") if part]
                    except ValueError:
                        parts = []
                    if parts:
                        aliases.update((parts[0], _compact_channel_slug(parts[0])))
                name = channel.get("name")
                if isinstance(name, str):
                    aliases.add(_compact_channel_slug(name))
                page_url = channel.get("page_url")
                if provider == "jagobd" and isinstance(page_url, str):
                    try:
                        page = urlsplit(page_url)
                        page_parts = [part for part in page.path.split("/") if part]
                    except ValueError:
                        page_parts = []
                        page = None
                    if page and page.scheme == "https" and page.hostname == "www.jagobd.com" and page_parts:
                        aliases.update((page_parts[-1], _compact_channel_slug(page_parts[-1])))
                if (
                    aliases
                    and channel_slug in aliases
                ):
                    matches.append({**channel, "provider": provider})
        if not matches:
            raise HTTPException(status_code=404, detail="Channel path was not found in a saved catalogue.")
        if len(matches) > 1:
            raise HTTPException(
                status_code=409,
                detail="Channel path is ambiguous; select a provider with the provider query parameter.",
            )
        return matches[0]

    def merged_channel_for_slug(channel_slug: str) -> dict[str, Any] | None:
        path = saved_catalogue_file("merged")
        if not path.is_file():
            return None
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise HTTPException(status_code=500, detail="The merged catalogue is unreadable.") from error
        channels = document.get("channels") if isinstance(document, dict) else None
        if not isinstance(channels, list):
            raise HTTPException(status_code=500, detail="The merged catalogue is invalid.")

        matches = []
        for channel in channels:
            if not isinstance(channel, dict):
                continue
            key = channel.get("key")
            aliases = channel.get("aliases")
            names = [channel.get("name"), *(aliases if isinstance(aliases, list) else [])]
            compact_slug = _compact_channel_slug(channel_slug)
            compact_names = {
                compact_name
                for name in names
                if isinstance(name, str)
                for compact_name in [_compact_channel_slug(name)]
                if compact_name
            }
            exact_match = isinstance(key, str) and channel_slug.casefold() == key.casefold()
            compact_match = (
                isinstance(key, str)
                and bool(compact_slug)
                and (
                    compact_slug == _compact_channel_slug(key)
                    or compact_slug in compact_names
                )
            )
            if exact_match or compact_match:
                matches.append(channel)
        if len(matches) > 1:
            raise HTTPException(status_code=409, detail="Combined channel path is ambiguous.")
        return matches[0] if matches else None

    def merged_source_route(source: Any) -> tuple[str, str]:
        if not isinstance(source, dict):
            raise HTTPException(status_code=500, detail="Merged channel source metadata is invalid.")
        provider = source.get("provider")
        channel_path = source.get("channel_path")
        if provider not in PROVIDER_NAMES:
            raise HTTPException(status_code=500, detail="Merged channel source metadata is invalid.")
        if isinstance(channel_path, str):
            try:
                parsed_path = urlsplit(channel_path)
            except ValueError as error:
                raise HTTPException(status_code=500, detail="Merged channel source path is invalid.") from error
            parts = [part for part in parsed_path.path.split("/") if part]
            if (
                not parsed_path.scheme
                and not parsed_path.netloc
                and not parsed_path.query
                and not parsed_path.fragment
                and len(parts) == 2
                and parts[1] == "index.m3u8"
            ):
                return parts[0], provider

        page_url = source.get("page_url")
        if provider == "jagobd" and isinstance(page_url, str):
            try:
                page = urlsplit(page_url)
            except ValueError as error:
                raise HTTPException(status_code=500, detail="Merged channel source page is invalid.") from error
            parts = [part for part in page.path.split("/") if part]
            if page.scheme == "https" and page.hostname == "www.jagobd.com" and parts:
                return parts[-1], provider
        raise HTTPException(status_code=500, detail="Merged channel source path is invalid.")

    async def resolve_upstream_playlist(channel: dict[str, Any]) -> tuple[str, set[str]]:
        provider = str(channel["provider"])
        allowed_hosts = allowed_hosts_for_channel(channel)
        upstream_url = channel.get("m3u8")
        if not isinstance(upstream_url, str):
            raise PlaybackError("Channel has no upstream playlist.")
        if provider == "jagobd":
            page_url = channel.get("page_url")
            if isinstance(page_url, str):
                refreshed_channel = await run_in_threadpool(
                    _scrape_jagobd_channel,
                    {"name": str(channel.get("name", "Channel")), "url": page_url},
                )
                upstream_url = refreshed_channel["m3u8"]
        redirect_url = validate_upstream_url(upstream_url, allowed_hosts)
        if provider == "itcnbd":
            redirect_url = await run_in_threadpool(
                refresh_itcnbd_url,
                redirect_url,
                allowed_hosts,
            )
        return redirect_url, allowed_hosts

    def upstream_redirect(redirect_url: str) -> RedirectResponse:
        return RedirectResponse(
            url=redirect_url,
            status_code=302,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "no-store",
            },
        )

    async def read_merged_source_variants(
        source: Any,
    ) -> tuple[int, bool, list[tuple[str, str]]] | None:
        source_provider = "unknown"
        try:
            source_slug, source_provider = merged_source_route(source)
            candidate = channel_for_slug(source_slug, source_provider)
            referer = candidate.get("page_url") if source_provider == "jagobd" else None
            referer = referer if isinstance(referer, str) else None
            manifest_url: str | None = None
            allowed_hosts: set[str]
            if source_provider == "jagobd":
                allowed_hosts = allowed_hosts_for_channel(candidate)
                saved_url = candidate.get("m3u8")
                if isinstance(saved_url, str):
                    try:
                        manifest_url = validate_upstream_url(saved_url, allowed_hosts)
                        content, base_url = await run_in_threadpool(
                            fetch_hls_manifest,
                            manifest_url,
                            allowed_hosts,
                            referer,
                        )
                        return parse_hls_variants(content, base_url, allowed_hosts)
                    except (PlaybackError, ProviderError) as error:
                        LOGGER.debug(
                            "Saved Jagobd playlist for %s is unavailable; refreshing its page: %s",
                            source_slug,
                            error,
                        )

            manifest_url, allowed_hosts = await resolve_upstream_playlist(candidate)
            content, base_url = await run_in_threadpool(
                fetch_hls_manifest,
                manifest_url,
                allowed_hosts,
                referer,
            )
            return parse_hls_variants(content, base_url, allowed_hosts)
        except HTTPException as error:
            LOGGER.warning(
                "Merged source %s could not be added to its HLS master playlist: %s",
                source_provider,
                error.detail,
            )
        except (PlaybackError, ProviderError) as error:
            LOGGER.warning(
                "Merged source %s could not be added to its HLS master playlist: %s",
                source_provider,
                error,
            )
        return None

    async def build_merged_master_playlist(sources: list[Any]) -> str:
        source_variants = await asyncio.gather(
            *(read_merged_source_variants(source) for source in sources)
        )
        variants = [
            variant
            for result in source_variants
            if result is not None
            for variant in result[2]
        ]
        if not variants:
            raise HTTPException(
                status_code=502,
                detail="No merged channel source returned a valid HLS variant playlist.",
            )

        version = max((result[0] for result in source_variants if result is not None), default=3)
        independent = all(
            result[1]
            for result in source_variants
            if result is not None
        )
        lines = ["#EXTM3U", f"#EXT-X-VERSION:{version}"]
        if independent:
            lines.append("#EXT-X-INDEPENDENT-SEGMENTS")
        for stream_info, variant_url in variants:
            lines.extend((stream_info, variant_url))
        return "\n".join(lines) + "\n"

    def catalogue_summary(provider: str) -> dict[str, Any]:
        path = saved_catalogue_file(provider)
        summary: dict[str, Any] = {
            "provider": provider,
            "exists": path.is_file(),
            "channel_count": 0,
            "failure_count": 0,
            "complete": None,
            "scraped_at": None,
        }
        if not path.is_file():
            return summary
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            summary["error"] = "Saved catalogue could not be read as valid JSON."
            return summary
        if not isinstance(document, dict):
            summary["error"] = "Saved catalogue has an invalid document shape."
            return summary
        summary.update({
            "channel_count": document.get("channel_count", 0),
            "failure_count": document.get("failure_count", 0),
            "complete": document.get("complete"),
            "scraped_at": document.get("scraped_at"),
        })
        return summary

    def set_job(job_id: str, **updates: Any) -> None:
        with state_lock:
            job = state["jobs"].get(job_id)
            if job is not None:
                job.update(updates)
                job["updated_at"] = _utc_now()

    def run_job(job_id: str, selected: list[str], max_pages: int) -> None:
        for provider in selected:
            set_job(
                job_id,
                current_provider=provider,
                message=f"{provider}: catalogue collection started.",
            )
            with state_lock:
                job = state["jobs"][job_id]
                job["providers"][provider].update({
                    "status": "running",
                    "message": "Collecting channel catalogue.",
                })
            try:
                collector = PROVIDERS[provider]
                preserved_count = None
                if provider == "jagobd":
                    previous_catalogue = load_jagobd_catalogue(resolved_data_dir)
                    previous_channels = previous_catalogue["channels"] if previous_catalogue else []
                    path: Path | None = None

                    def save_jagobd_page(
                        snapshot: dict[str, Any],
                        page: int,
                        total_pages: int | None,
                    ) -> None:
                        nonlocal path
                        fresh_channels = snapshot["channels"]
                        merged_channels = _merge_jagobd_channels(previous_channels, fresh_channels)
                        progress_result = {
                            **snapshot,
                            "channels": merged_channels,
                            "channel_count": len(merged_channels),
                            "new_channel_count": snapshot["channel_count"],
                            "complete": False,
                        }
                        path = save_provider_json(resolved_data_dir, provider, progress_result)
                        if provider in MERGED_PROVIDERS:
                            build_merged_catalogue(resolved_data_dir)
                        total_label = str(total_pages) if total_pages is not None else "?"
                        with state_lock:
                            provider_job = state["jobs"][job_id]["providers"][provider]
                            provider_job.update({
                                "status": "running",
                                "message": (
                                    f"Page {page}/{total_label} processed; "
                                    f"JSON updated to {len(merged_channels)} channels."
                                ),
                                "channel_count": len(merged_channels),
                                "failure_count": snapshot["failure_count"],
                                "pages_processed": page,
                                "total_pages": total_pages,
                                "file_name": path.name,
                            })
                            state["jobs"][job_id]["updated_at"] = _utc_now()

                    result = collector(max_pages=max_pages, on_page=save_jagobd_page)
                    previous_count = len(previous_channels)
                    if previous_count >= 10 and result["channel_count"] < previous_count // 2:
                        preserved_count = previous_count
                        fresh_channel_count = result["channel_count"]
                        merged_channels = _merge_jagobd_channels(previous_channels, result["channels"])
                        result = {
                            **result,
                            "channels": merged_channels,
                            "channel_count": len(merged_channels),
                            "new_channel_count": fresh_channel_count,
                            "complete": False,
                            "preserved_previous_count": previous_count,
                        }
                else:
                    result = collector(max_pages=max_pages) if provider == "aynaott" else collector()
                path = save_provider_json(resolved_data_dir, provider, result)
                if provider in MERGED_PROVIDERS:
                    build_merged_catalogue(resolved_data_dir)
            except CatalogueSafetyError as error:
                with state_lock:
                    state["jobs"][job_id]["providers"][provider].update({
                        "status": "failed",
                        "message": str(error),
                    })
                continue
            except ProviderError as error:
                with state_lock:
                    state["jobs"][job_id]["providers"][provider].update({
                        "status": "failed",
                        "message": str(error),
                    })
                continue
            except OSError as error:
                LOGGER.exception("Could not save %s catalogue.", provider)
                with state_lock:
                    state["jobs"][job_id]["providers"][provider].update({
                        "status": "failed",
                        "message": f"Could not save catalogue: {error}",
                    })
                continue
            provider_status = (
                "partial"
                if preserved_count is not None
                else "completed"
                if result["complete"]
                else "partial"
            )
            if preserved_count is not None:
                provider_message = (
                    f"Kept previous catalogue ({preserved_count} channels) and "
                    f"merged {result['new_channel_count']} new result(s)."
                )
            elif provider == "jagobd" and result["complete"]:
                provider_message = (
                    f"Saved {result['channel_count']} channels from "
                    f"{result['pages_processed']} Jagobd page(s)."
                )
            elif provider == "jagobd":
                provider_message = (
                    f"Saved partial results from {result.get('pages_processed', 0)} Jagobd page(s); "
                    f"{result['failure_count']} channel(s) failed."
                )
            elif result["complete"]:
                provider_message = f"Saved {result['channel_count']} channels."
            else:
                provider_message = f"Saved partial results; {result['failure_count']} channel(s) failed."
            with state_lock:
                state["jobs"][job_id]["providers"][provider].update({
                    "status": provider_status,
                    "message": provider_message,
                    "channel_count": result["channel_count"],
                    "failure_count": result["failure_count"],
                    "file_name": path.name,
                    "pages_processed": result.get("pages_processed"),
                    "total_pages": result.get("total_pages"),
                })

        with state_lock:
            job = state["jobs"][job_id]
            provider_states = [item["status"] for item in job["providers"].values()]
            if all(item == "completed" for item in provider_states):
                job["status"] = "completed"
                job["message"] = "All selected provider catalogues completed."
            elif any(item in {"completed", "partial"} for item in provider_states):
                job["status"] = "partial"
                job["message"] = "Collection finished with one or more incomplete providers."
            else:
                job["status"] = "failed"
                job["message"] = "No selected provider catalogue completed."
            job["current_provider"] = None
            job["updated_at"] = _utc_now()
            if state["active_job"] == job_id:
                state["active_job"] = None

    def mark_unexpected_failure(job_id: str, future: Future[None]) -> None:
        error = future.exception()
        if error is None:
            return
        LOGGER.error(
            "Unexpected scrape job failure (%s).",
            type(error).__name__,
            exc_info=(type(error), error, error.__traceback__),
        )
        with state_lock:
            job = state["jobs"].get(job_id)
            if job is None or job["status"] not in {"queued", "running"}:
                return
            current = job.get("current_provider")
            if current and job["providers"][current]["status"] == "running":
                job["providers"][current].update({
                    "status": "failed",
                    "message": "Unexpected internal error. See server logs.",
                })
            job.update({
                "status": "failed",
                "current_provider": None,
                "message": "Scrape stopped because of an unexpected internal error.",
                "updated_at": _utc_now(),
            })
            if state["active_job"] == job_id:
                state["active_job"] = None

    def enqueue_scrape(selected: list[str], max_pages: int) -> dict[str, Any]:
        now = _utc_now()
        job_id = secrets.token_urlsafe(18)
        job = {
            "id": job_id,
            "status": "queued",
            "providers": {
                provider: {
                    "status": "queued",
                    "message": "Waiting to start.",
                    "channel_count": None,
                    "failure_count": None,
                    "file_name": None,
                    "pages_processed": None,
                    "total_pages": None,
                }
                for provider in selected
            },
            "current_provider": None,
            "message": "Scrape job queued.",
            "created_at": now,
            "updated_at": now,
        }
        with state_lock:
            active_id = state["active_job"]
            if active_id and state["jobs"][active_id]["status"] in {"queued", "running"}:
                raise HTTPException(status_code=409, detail="A scrape is already in progress.")
            state["jobs"][job_id] = job
            state["active_job"] = job_id
            while len(state["jobs"]) > 20:
                oldest_id = next(iter(state["jobs"]))
                if oldest_id == job_id or oldest_id == state["active_job"]:
                    break
                del state["jobs"][oldest_id]
            future = state["executor"].submit(run_job, job_id, selected, max_pages)
            future.add_done_callback(lambda completed: mark_unexpected_failure(job_id, completed))
        return job

    async def scheduled_scrape_loop() -> None:
        while True:
            await asyncio.sleep(SCRAPE_INTERVAL_SECONDS)
            try:
                job = enqueue_scrape(list(PROVIDERS), SCHEDULED_SCRAPE_MAX_PAGES)
            except HTTPException as error:
                if error.status_code != 409:
                    raise
                LOGGER.info("Scheduled channel collection skipped because another scrape is active.")
                continue
            LOGGER.info("Scheduled channel collection queued (job %s).", job["id"])

    @app.get("/", response_class=FileResponse)
    async def dashboard(_: str = Depends(require_admin)):
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/csrf")
    async def get_csrf(_: str = Depends(require_admin)):
        return JSONResponse({"token": csrf_token}, headers={"Cache-Control": "no-store"})

    @app.get("/api/status")
    async def get_status(_: str = Depends(require_admin)):
        with state_lock:
            active_job_id = state["active_job"]
            active_job = copy.deepcopy(state["jobs"].get(active_job_id)) if active_job_id else None
            recent_jobs = [copy.deepcopy(item) for item in list(state["jobs"].values())[-10:]]
        return JSONResponse(
            {
                "providers": [
                    *(catalogue_summary(provider) for provider in PROVIDER_NAMES),
                    catalogue_summary("merged"),
                ],
                "active_job": active_job,
                "recent_jobs": recent_jobs,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/scrape", status_code=status.HTTP_202_ACCEPTED)
    async def start_scrape(
        payload: ScrapeRequest,
        _: str = Depends(require_admin),
        __: None = Depends(require_csrf),
    ):
        selected = list(PROVIDER_NAMES) if payload.provider == "all" else [payload.provider]
        job = enqueue_scrape(selected, payload.max_pages)
        return JSONResponse(job, status_code=status.HTTP_202_ACCEPTED, headers={"Cache-Control": "no-store"})

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: str, _: str = Depends(require_admin)):
        with state_lock:
            job = state["jobs"].get(job_id)
            if job is None:
                raise HTTPException(status_code=404, detail="Scrape job not found.")
            result = copy.deepcopy(job)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/api/catalogues/{provider}/download")
    async def download_catalogue(provider: str, _: str = Depends(require_admin)):
        path = saved_catalogue_file(provider)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="No saved catalogue for this provider.")
        return FileResponse(
            path,
            media_type="application/json",
            filename=path.name,
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/api/catalogues/{provider}")
    async def read_catalogue(provider: str, _: str = Depends(require_admin)):
        path = saved_catalogue_file(provider)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="No saved catalogue for this provider.")
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise HTTPException(status_code=500, detail="Saved catalogue is unreadable.") from error
        return JSONResponse(document, headers={"Cache-Control": "private, no-store"})

    @app.get("/api/playback-channels")
    async def read_playback_channels(_: str = Depends(require_admin)):
        path = saved_catalogue_file("merged")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="No saved combined channel catalogue.")
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise HTTPException(status_code=500, detail="Combined channel catalogue is unreadable.") from error
        channels = document.get("channels") if isinstance(document, dict) else None
        if not isinstance(channels, list):
            raise HTTPException(status_code=500, detail="Combined channel catalogue has an invalid shape.")

        playback_channels = []
        for channel in channels:
            if not isinstance(channel, dict):
                raise HTTPException(status_code=500, detail="Combined channel entry is invalid.")
            name = channel.get("name")
            channel_path = channel.get("path")
            providers = channel.get("providers", [])
            if (
                not isinstance(name, str)
                or not isinstance(channel_path, str)
                or re.fullmatch(r"/[A-Za-z0-9_-]+/index\.m3u8", channel_path) is None
                or not isinstance(providers, list)
            ):
                raise HTTPException(status_code=500, detail="Combined channel entry is invalid.")
            playback_channels.append({
                "name": name,
                "path": channel_path,
                "providers": providers,
            })
        return JSONResponse(
            {"channels": playback_channels},
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/{channel_slug}/{filename}")
    async def serve_channel_playlist(
        request: Request,
        channel_slug: str,
        filename: str,
    ):
        if filename not in {"index.m3u8", "mono.m3u8", "stereo.m3u8"}:
            raise HTTPException(status_code=404, detail="Unknown channel playlist.")
        provider_hint = request.query_params.get("provider")
        channel = None
        if filename == "index.m3u8" and provider_hint is None:
            merged_channel = merged_channel_for_slug(channel_slug)
            if merged_channel is not None:
                sources = merged_channel.get("sources")
                if not isinstance(sources, list) or not sources:
                    raise HTTPException(status_code=500, detail="Combined channel sources are invalid.")
                if len(sources) > 1:
                    playlist = await build_merged_master_playlist(sources)
                    return PlainTextResponse(
                        playlist,
                        media_type="application/vnd.apple.mpegurl",
                        headers={
                            "Access-Control-Allow-Origin": "*",
                            "Cache-Control": "no-store",
                        },
                    )
                source_slug, provider_hint = merged_source_route(sources[0])
                channel = channel_for_slug(source_slug, provider_hint)
        if channel is None:
            channel = channel_for_slug(channel_slug, provider_hint)
        try:
            redirect_url, _ = await resolve_upstream_playlist(channel)
            return upstream_redirect(redirect_url)
        except (PlaybackError, ProviderError) as error:
            raise HTTPException(status_code=502, detail=str(error)) from error

    app.state.data_dir = resolved_data_dir
    app.state.jobs = state["jobs"]
    app.state.csrf_token = csrf_token
    return app


app = create_app()
