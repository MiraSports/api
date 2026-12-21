from __future__ import annotations

import asyncio
import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

from stream_control import web
from stream_control.playback import PlaybackError


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary_directory = TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name)
        self.password = "a-test-password-that-is-long-enough"
        self.app = web.create_app(
            data_dir=self.data_dir,
            port=8000,
            admin_password=self.password,
        )
        self.lifespan_context = self.app.router.lifespan_context(self.app)
        await self.lifespan_context.__aenter__()
        transport = ASGITransport(app=self.app)
        self.client = AsyncClient(transport=transport, base_url="http://127.0.0.1:8000")
        await self.client.__aenter__()
        self.auth = ("admin", self.password)
        csrf = await self.client.get("/api/csrf", auth=self.auth)
        self.assertEqual(csrf.status_code, 200)
        self.csrf_headers = {
            "Origin": "http://127.0.0.1:8000",
            "X-CSRF-Token": csrf.json()["token"],
        }

    async def asyncTearDown(self) -> None:
        await self.client.__aexit__(None, None, None)
        await self.lifespan_context.__aexit__(None, None, None)
        self.temporary_directory.cleanup()

    async def test_scheduler_queues_all_provider_collections(self) -> None:
        scheduled_data = self.data_dir / "scheduled"
        collected: list[str] = []

        def fake_collector(provider: str):
            def collect(**_: object) -> dict[str, object]:
                collected.append(provider)
                return {
                    "provider": provider,
                    "complete": True,
                    "channel_count": 0,
                    "failure_count": 0,
                    "channels": [],
                    "failures": [],
                    "pages_processed": 0,
                    "total_pages": 0,
                }

            return collect

        collectors = {
            provider: fake_collector(provider)
            for provider in web.PROVIDER_NAMES
        }
        app = web.create_app(
            data_dir=scheduled_data,
            port=8001,
            admin_password=self.password,
        )
        with (
            patch.object(web, "SCRAPE_INTERVAL_SECONDS", 0.01),
            patch.dict(web.PROVIDERS, collectors),
        ):
            async with app.router.lifespan_context(app):
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    jobs = list(app.state.jobs.values())
                    if jobs and jobs[-1]["status"] not in {"queued", "running"}:
                        break
                    await asyncio.sleep(0.01)

                self.assertTrue(jobs)
                self.assertEqual(jobs[-1]["status"], "completed")
                self.assertEqual(set(collected), set(web.PROVIDER_NAMES))
                self.assertEqual(set(jobs[-1]["providers"]), set(web.PROVIDER_NAMES))

    async def test_dashboard_requires_admin_authentication(self) -> None:
        response = await self.client.get("/")
        self.assertEqual(response.status_code, 401)
        self.assertIn("basic", response.headers["www-authenticate"].lower())

    async def test_healthcheck_is_public_for_platform_probe(self) -> None:
        transport = ASGITransport(app=self.app)
        async with AsyncClient(
            transport=transport,
            base_url="https://railway-probe.internal",
        ) as probe_client:
            response = await probe_client.get("/healthz")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "ok")

    async def test_playback_channel_list_returns_safe_local_paths_for_dashboard(self) -> None:
        (self.data_dir / "merged_channels.json").write_text(
            json.dumps({
                "provider": "merged",
                "channels": [{
                    "name": "Demo Channel",
                    "path": "/demo-channel/index.m3u8",
                    "providers": ["aynaott", "sm_iptv"],
                    "sources": [{"url": "https://upstream.example/private.m3u8"}],
                }],
            }),
            encoding="utf-8",
        )
        unauthorized = await self.client.get("/api/playback-channels")
        response = await self.client.get("/api/playback-channels", auth=self.auth)

        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "channels": [{
                "name": "Demo Channel",
                "path": "/demo-channel/index.m3u8",
                "providers": ["aynaott", "sm_iptv"],
            }],
        })
        self.assertNotIn("upstream.example", response.text)

    async def test_channel_playlists_redirect_to_validated_upstream_urls(self) -> None:
        catalogue = {
            "provider": "aynaott",
            "channels": [{
                "name": "Demo Channel",
                "path": "/demo/index.m3u8",
                "m3u8": "https://media.example/master.m3u8",
                "all_urls": ["https://media.example/master.m3u8"],
                "provider": "aynaott",
            }, {
                "name": "T Sports HD",
                "path": "/t-sports-hd/index.m3u8",
                "m3u8": "https://media.example/tsports/master.m3u8",
                "all_urls": ["https://media.example/tsports/master.m3u8"],
                "provider": "aynaott",
            }, {
                "name": "ITC Test",
                "path": "/itc-test/index.m3u8",
                "m3u8": "https://s1.itcnbd.live/itc/index.m3u8?token=stale",
                "all_urls": ["https://s1.itcnbd.live/itc/index.m3u8?token=stale"],
                "provider": "itcnbd",
            }],
        }
        (self.data_dir / "aynaott.json").write_text(json.dumps(catalogue), encoding="utf-8")
        (self.data_dir / "jagobd.json").write_text(
            json.dumps({
                "provider": "jagobd",
                "channels": [{
                    "name": "Duplicate Demo Channel",
                    "path": "/demo/index.m3u8",
                    "m3u8": "https://static.jagobd.com.bd/master.m3u8",
                    "page_url": "https://www.jagobd.com/demo",
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "itcnbd.json").write_text(
            json.dumps({
                "provider": "itcnbd",
                "channels": [{
                    "name": "ITC Test",
                    "path": "/itc-test/index.m3u8",
                    "m3u8": "https://s1.itcnbd.live/itc/index.m3u8?token=stale",
                    "all_urls": ["https://s1.itcnbd.live/itc/index.m3u8?token=stale"],
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "sm_iptv.json").write_text(
            json.dumps({
                "provider": "sm_iptv",
                "channels": [{
                    "name": "SM Demo",
                    "path": "/sm-demo/index.m3u8",
                    "m3u8": "https://drk6xq0vhn.gpcdn.net/hls/sm-demo.m3u8",
                    "all_urls": ["https://drk6xq0vhn.gpcdn.net/hls/sm-demo.m3u8"],
                }],
            }),
            encoding="utf-8",
        )

        with (
            patch.object(
                web,
                "refresh_itcnbd_url",
                return_value="https://s1.itcnbd.live/itc/index.m3u8?token=fresh",
            ) as refresh_itcnbd,
            patch.object(
                web,
                "_scrape_jagobd_channel",
                return_value={
                    "m3u8": "https://static.jagobd.com.bd/refreshed.m3u8?wmsauthsign=signed",
                },
            ) as scrape_jagobd,
        ):
            ambiguous = await self.client.get("/demo/index.m3u8")
            demo = await self.client.get("/demo/index.m3u8?provider=aynaott")
            browser_navigation = await self.client.get(
                "/tsportshd/index.m3u8",
                headers={
                    "Accept": "text/html",
                    "Origin": "https://watch.example",
                    "Sec-Fetch-Mode": "navigate",
                },
            )
            tsports = await self.client.get("/tsportshd/index.m3u8")
            mono = await self.client.get("/tsportshd/mono.m3u8")
            stereo = await self.client.get("/tsportshd/stereo.m3u8")
            jagobd = await self.client.get("/demo/index.m3u8?provider=jagobd")
            itcnbd = await self.client.get("/itc-test/index.m3u8?provider=itcnbd")
            sm_iptv = await self.client.get("/sm-demo/index.m3u8")
            removed_proxy = await self.client.get("/demo/_proxy/old-reference")

        self.assertEqual(ambiguous.status_code, 409)
        self.assertEqual(browser_navigation.status_code, 302)
        self.assertEqual(browser_navigation.headers["location"], "https://media.example/tsports/master.m3u8")
        self.assertEqual(browser_navigation.headers["access-control-allow-origin"], "*")
        self.assertEqual(demo.status_code, 302)
        self.assertEqual(demo.headers["location"], "https://media.example/master.m3u8")
        for response in (tsports, mono, stereo):
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["location"], "https://media.example/tsports/master.m3u8")
            self.assertEqual(response.headers["access-control-allow-origin"], "*")
        self.assertEqual(jagobd.status_code, 302)
        self.assertEqual(
            jagobd.headers["location"],
            "https://static.jagobd.com.bd/refreshed.m3u8?wmsauthsign=signed",
        )
        self.assertEqual(itcnbd.status_code, 302)
        self.assertEqual(
            itcnbd.headers["location"],
            "https://s1.itcnbd.live/itc/index.m3u8?token=fresh",
        )
        self.assertEqual(sm_iptv.status_code, 302)
        self.assertEqual(
            sm_iptv.headers["location"],
            "https://drk6xq0vhn.gpcdn.net/hls/sm-demo.m3u8",
        )
        refresh_itcnbd.assert_called_once_with(
            "https://s1.itcnbd.live/itc/index.m3u8?token=stale",
            {"s1.itcnbd.live"},
        )
        self.assertEqual(removed_proxy.status_code, 404)
        self.assertEqual(scrape_jagobd.call_count, 1)

    async def test_combined_channel_returns_master_with_provider_variants(self) -> None:
        (self.data_dir / "aynaott.json").write_text(
            json.dumps({
                "provider": "aynaott",
                "channels": [{
                    "name": "Gazi TV",
                    "path": "/gazi-tv/index.m3u8",
                    "m3u8": "https://media.example/gazi.m3u8",
                    "all_urls": ["https://media.example/gazi.m3u8"],
                }, {
                    "name": "T Sports HD",
                    "path": "/t-sports-hd/index.m3u8",
                    "m3u8": "https://media.example/tsports.m3u8",
                    "all_urls": ["https://media.example/tsports.m3u8"],
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "sm_iptv.json").write_text(
            json.dumps({
                "provider": "sm_iptv",
                "channels": [{
                    "name": "Gazi Television GTV",
                    "path": "/gazi-television-gtv/index.m3u8",
                    "m3u8": "https://backup.example/gtv.m3u8",
                    "all_urls": ["https://backup.example/gtv.m3u8"],
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "merged_channels.json").write_text(
            json.dumps({
                "provider": "merged",
                "channels": [
                    {
                        "key": "gtv",
                        "name": "GTV",
                        "path": "/gtv/index.m3u8",
                        "sources": [
                            {
                                "provider": "aynaott",
                                "channel_name": "Gazi TV",
                                "channel_path": "/gazi-tv/index.m3u8",
                                "url": "https://media.example/gazi.m3u8",
                            },
                            {
                                "provider": "sm_iptv",
                                "channel_name": "Gazi Television GTV",
                                "channel_path": "/gazi-television-gtv/index.m3u8",
                                "url": "https://backup.example/gtv.m3u8",
                            },
                        ],
                    },
                    {
                        "key": "tsportshd",
                        "name": "T Sports HD",
                        "path": "/tsportshd/index.m3u8",
                        "sources": [{
                            "provider": "aynaott",
                            "channel_name": "T Sports HD",
                            "channel_path": "/t-sports-hd/index.m3u8",
                            "url": "https://media.example/tsports.m3u8",
                        }],
                    },
                ],
            }),
            encoding="utf-8",
        )

        manifests = {
            "https://media.example/gazi.m3u8": (
                "#EXTM3U\n#EXT-X-VERSION:4\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720\n"
                "gazi-720.m3u8\n"
            ),
            "https://backup.example/gtv.m3u8": (
                "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1800000,RESOLUTION=1280x720\n"
                "https://backup.example/gtv-720.m3u8\n"
            ),
        }
        with patch.object(
            web,
            "fetch_hls_manifest",
            side_effect=lambda url, *_: (manifests[url], url),
        ) as fetch_manifest:
            response = await self.client.get("/gtv/index.m3u8")

        self.assertEqual(response.status_code, 200)
        self.assertIn("application/vnd.apple.mpegurl", response.headers["content-type"])
        self.assertEqual(response.headers["access-control-allow-origin"], "*")
        self.assertIn("#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720", response.text)
        self.assertIn("https://media.example/gazi-720.m3u8", response.text)
        self.assertIn("#EXT-X-STREAM-INF:BANDWIDTH=1800000,RESOLUTION=1280x720", response.text)
        self.assertIn("https://backup.example/gtv-720.m3u8", response.text)
        self.assertEqual(fetch_manifest.call_count, 2)
        primary = await self.client.get("/gazi-tv/index.m3u8?provider=aynaott")
        backup = await self.client.get(
            "/gazi-television-gtv/index.m3u8?provider=sm_iptv",
        )
        self.assertEqual(primary.status_code, 302)
        self.assertEqual(primary.headers["location"], "https://media.example/gazi.m3u8")
        self.assertEqual(backup.status_code, 302)
        self.assertEqual(backup.headers["location"], "https://backup.example/gtv.m3u8")
        tsports = await self.client.get("/tsportshd/index.m3u8")
        self.assertEqual(tsports.status_code, 302)
        self.assertEqual(tsports.headers["location"], "https://media.example/tsports.m3u8")

    async def test_combined_jagobd_uses_valid_saved_playlist_without_refreshing_page(self) -> None:
        page_url = "https://www.jagobd.com/channel-one"
        saved_playlist = "https://static.jagobd.com.bd/channel-one.m3u8"
        (self.data_dir / "jagobd.json").write_text(
            json.dumps({
                "provider": "jagobd",
                "channels": [{
                    "name": "Channel One",
                    "path": "/channel-one/index.m3u8",
                    "page_url": page_url,
                    "m3u8": saved_playlist,
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "sm_iptv.json").write_text(
            json.dumps({
                "provider": "sm_iptv",
                "channels": [{
                    "name": "Channel One HD",
                    "path": "/channel-one-hd/index.m3u8",
                    "m3u8": "https://backup.example/channel-one.m3u8",
                    "all_urls": ["https://backup.example/channel-one.m3u8"],
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "merged_channels.json").write_text(
            json.dumps({
                "provider": "merged",
                "channels": [{
                    "key": "channelone",
                    "name": "Channel One",
                    "path": "/channelone/index.m3u8",
                    "sources": [
                        {
                            "provider": "jagobd",
                            "channel_name": "Channel One",
                            "channel_path": "/channel-one/index.m3u8",
                            "page_url": page_url,
                            "url": saved_playlist,
                        },
                        {
                            "provider": "sm_iptv",
                            "channel_name": "Channel One HD",
                            "channel_path": "/channel-one-hd/index.m3u8",
                            "url": "https://backup.example/channel-one.m3u8",
                        },
                    ],
                }],
            }),
            encoding="utf-8",
        )

        with (
            patch.object(
                web,
                "fetch_hls_manifest",
                return_value=(
                    "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\nchannel-one-media.m3u8\n",
                    saved_playlist,
                ),
            ),
            patch.object(web, "_scrape_jagobd_channel") as scrape_jagobd,
        ):
            response = await self.client.get("/channelone/index.m3u8")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "https://static.jagobd.com.bd/channel-one-media.m3u8",
            response.text,
        )
        scrape_jagobd.assert_not_called()

    async def test_al_jazeera_master_flattens_both_provider_manifests(self) -> None:
        jagobd_url = "https://static.jagobd.com.bd/aljazeera.m3u8"
        sm_iptv_url = "https://drk6xq0vhn.gpcdn.net/hls/al_jazeera_int.m3u8"
        (self.data_dir / "jagobd.json").write_text(
            json.dumps({
                "provider": "jagobd",
                "channels": [{
                    "name": "Al Jazeera",
                    "path": "/al-jazeera/index.m3u8",
                    "page_url": "https://www.jagobd.com/aljazeera",
                    "m3u8": jagobd_url,
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "sm_iptv.json").write_text(
            json.dumps({
                "provider": "sm_iptv",
                "channels": [{
                    "name": "Al Jazeera",
                    "path": "/al-jazeera/index.m3u8",
                    "m3u8": sm_iptv_url,
                    "all_urls": [sm_iptv_url],
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "merged_channels.json").write_text(
            json.dumps({
                "provider": "merged",
                "channels": [{
                    "key": "aljazeera",
                    "name": "Al Jazeera",
                    "path": "/aljazeera/index.m3u8",
                    "sources": [
                        {
                            "provider": "jagobd",
                            "channel_name": "Al Jazeera",
                            "channel_path": "/al-jazeera/index.m3u8",
                            "page_url": "https://www.jagobd.com/aljazeera",
                            "url": jagobd_url,
                        },
                        {
                            "provider": "sm_iptv",
                            "channel_name": "Al Jazeera",
                            "channel_path": "/al-jazeera/index.m3u8",
                            "url": sm_iptv_url,
                        },
                    ],
                }],
            }),
            encoding="utf-8",
        )
        manifests = {
            jagobd_url: (
                "#EXTM3U\n#EXT-X-VERSION:4\n"
                '#EXT-X-STREAM-INF:BANDWIDTH=7900000,AVERAGE-BANDWIDTH=6320000,'
                'RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",CLOSED-CAPTIONS=NONE\n'
                "aljazeera-1080.m3u8\n"
            ),
            sm_iptv_url: (
                "#EXTM3U\n#EXT-X-VERSION:3\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=1600000,RESOLUTION=1280x720\n"
                "https://drk6xq0vhn.gpcdn.net/hls/al_jazeera_int_720/index.m3u8\n"
            ),
        }
        with patch.object(
            web,
            "fetch_hls_manifest",
            side_effect=lambda url, *_: (manifests[url], url),
        ):
            response = await self.client.get("/aljazeera/index.m3u8")

        self.assertEqual(response.status_code, 200)
        self.assertIn("https://static.jagobd.com.bd/aljazeera-1080.m3u8", response.text)
        self.assertIn(
            "https://drk6xq0vhn.gpcdn.net/hls/al_jazeera_int_720/index.m3u8",
            response.text,
        )
        self.assertNotIn(jagobd_url, response.text)
        self.assertNotIn(sm_iptv_url, response.text)

    async def test_combined_channel_returns_502_when_no_hls_source_is_available(self) -> None:
        (self.data_dir / "aynaott.json").write_text(
            json.dumps({
                "provider": "aynaott",
                "channels": [{
                    "name": "First",
                    "path": "/first/index.m3u8",
                    "m3u8": "https://media.example/first.m3u8",
                    "all_urls": ["https://media.example/first.m3u8"],
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "sm_iptv.json").write_text(
            json.dumps({
                "provider": "sm_iptv",
                "channels": [{
                    "name": "Second",
                    "path": "/second/index.m3u8",
                    "m3u8": "https://backup.example/second.m3u8",
                    "all_urls": ["https://backup.example/second.m3u8"],
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "merged_channels.json").write_text(
            json.dumps({
                "provider": "merged",
                "channels": [{
                    "key": "combined",
                    "name": "Combined",
                    "path": "/combined/index.m3u8",
                    "sources": [
                        {
                            "provider": "aynaott",
                            "channel_name": "First",
                            "channel_path": "/first/index.m3u8",
                            "url": "https://media.example/first.m3u8",
                        },
                        {
                            "provider": "sm_iptv",
                            "channel_name": "Second",
                            "channel_path": "/second/index.m3u8",
                            "url": "https://backup.example/second.m3u8",
                        },
                    ],
                }],
            }),
            encoding="utf-8",
        )
        with patch.object(web, "fetch_hls_manifest", side_effect=PlaybackError("Unavailable.")):
            response = await self.client.get("/combined/index.m3u8")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.json()["detail"],
            "No merged channel source returned a valid HLS variant playlist.",
        )

    async def test_combined_jagobd_source_without_saved_path_uses_its_page_slug(self) -> None:
        page_url = "https://www.jagobd.com/channeli"
        (self.data_dir / "jagobd.json").write_text(
            json.dumps({
                "provider": "jagobd",
                "channels": [{
                    "name": "Channeli",
                    "page_url": page_url,
                    "m3u8": "https://static.jagobd.com.bd/channel-i.m3u8",
                }],
            }),
            encoding="utf-8",
        )
        (self.data_dir / "merged_channels.json").write_text(
            json.dumps({
                "provider": "merged",
                "channels": [{
                    "key": "channeli",
                    "name": "Channel I",
                    "path": "/channeli/index.m3u8",
                    "sources": [{
                        "provider": "jagobd",
                        "channel_name": "Channeli",
                        "page_url": page_url,
                        "url": "https://static.jagobd.com.bd/channel-i.m3u8",
                    }],
                }],
            }),
            encoding="utf-8",
        )
        with patch.object(
            web,
            "_scrape_jagobd_channel",
            return_value={
                "m3u8": "https://static.jagobd.com.bd/refreshed.m3u8?wmsauthsign=fresh",
            },
        ) as scrape_jagobd:
            response = await self.client.get("/channeli/index.m3u8")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.headers["location"],
            "https://static.jagobd.com.bd/refreshed.m3u8?wmsauthsign=fresh",
        )
        scrape_jagobd.assert_called_once_with(
            {"name": "Channeli", "url": page_url},
        )

    async def test_explicit_admin_password_is_accepted(self) -> None:
        app = web.create_app(
            data_dir=self.data_dir,
            port=5173,
            admin_password="admin",
        )
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport,
                base_url="http://127.0.0.1:5173",
                auth=("admin", "admin"),
            ) as admin_client:
                response = await admin_client.get("/")
        self.assertEqual(response.status_code, 200)

    async def test_host_guard_rejects_non_local_host_names(self) -> None:
        response = await self.client.get("/", headers={"Host": "attacker.example"}, auth=self.auth)
        self.assertEqual(response.status_code, 400)

    async def test_exact_https_tunnel_origin_can_access_dashboard(self) -> None:
        app = web.create_app(
            data_dir=self.data_dir,
            port=5173,
            admin_password=self.password,
            allowed_origins={"https://control.example.com"},
        )
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport,
                base_url="https://control.example.com",
                auth=self.auth,
            ) as tunneled_client:
                page = await tunneled_client.get("/")
                csrf = await tunneled_client.get("/api/csrf")
                rejected = await tunneled_client.post(
                    "/api/scrape",
                    json={"provider": "aynaott"},
                    headers={
                        "Origin": "https://control.example.com",
                        "X-CSRF-Token": "invalid",
                    },
                )
        self.assertEqual(page.status_code, 200)
        self.assertEqual(csrf.status_code, 200)
        self.assertEqual(rejected.status_code, 403)

    async def test_railway_public_domain_is_allowed_without_manual_origin_setting(self) -> None:
        with patch.dict(
            "os.environ",
            {"RAILWAY_PUBLIC_DOMAIN": "stream-control.up.railway.app"},
            clear=False,
        ):
            app = web.create_app(
                data_dir=self.data_dir,
                port=5173,
                admin_password=self.password,
            )
            async with app.router.lifespan_context(app):
                transport = ASGITransport(app=app)
                async with AsyncClient(
                    transport=transport,
                    base_url="https://stream-control.up.railway.app",
                    auth=self.auth,
                ) as railway_client:
                    allowed = await railway_client.get("/")
                async with AsyncClient(
                    transport=transport,
                    base_url="https://other.up.railway.app",
                    auth=self.auth,
                ) as other_client:
                    rejected = await other_client.get("/")

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(rejected.status_code, 400)

    async def test_cloudflare_https_tunnel_needs_no_manual_hostname_allowlist(self) -> None:
        (self.data_dir / "aynaott.json").write_text(
            json.dumps({
                "provider": "aynaott",
                "channels": [{
                    "name": "Demo Channel",
                    "path": "/demo/index.m3u8",
                    "m3u8": "https://media.example/master.m3u8",
                    "provider": "aynaott",
                }],
            }),
            encoding="utf-8",
        )
        app = web.create_app(data_dir=self.data_dir, port=5173, admin_password=self.password)
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport,
                base_url="https://random-tunnel.example",
                auth=self.auth,
            ) as tunneled_client:
                blocked_without_proxy_headers = await tunneled_client.get("/")
                headers = {
                    "CF-Ray": "test-ray-id",
                    "X-Forwarded-Proto": "https",
                }
                page = await tunneled_client.get("/", headers=headers)
                csrf = await tunneled_client.get("/api/csrf", headers=headers)
                playback_without_token = await tunneled_client.get(
                    "/demo/index.m3u8",
                    headers=headers,
                )
                rejected = await tunneled_client.post(
                    "/api/scrape",
                    json={"provider": "aynaott"},
                    headers={
                        **headers,
                        "Origin": "https://random-tunnel.example",
                        "X-CSRF-Token": "invalid",
                    },
                )
        self.assertEqual(blocked_without_proxy_headers.status_code, 400)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(csrf.status_code, 200)
        self.assertEqual(playback_without_token.status_code, 302)
        self.assertEqual(
            playback_without_token.headers["location"],
            "https://media.example/master.m3u8",
        )
        self.assertEqual(rejected.status_code, 403)

    def test_tunnel_origin_must_be_exact_https_origin(self) -> None:
        for value in ("http://control.example.com", "https://*.example.com", "https://control.example.com/path"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                web._configured_remote_origins(value)

    async def test_scrape_requires_csrf_token_and_same_origin(self) -> None:
        no_token = await self.client.post("/api/scrape", json={"provider": "aynaott"}, auth=self.auth)
        wrong_origin = await self.client.post(
            "/api/scrape",
            json={"provider": "aynaott"},
            headers={**self.csrf_headers, "Origin": "http://attacker.example"},
            auth=self.auth,
        )
        self.assertEqual(no_token.status_code, 403)
        self.assertEqual(wrong_origin.status_code, 403)

    async def test_scrape_job_saves_catalogue_and_protects_download(self) -> None:
        fake_result = {
            "provider": "aynaott",
            "complete": True,
            "channel_count": 1,
            "failure_count": 0,
            "channels": [{"name": "Owned Channel", "m3u8": "https://streams.example/live.m3u8"}],
            "failures": [],
        }
        with patch.dict(web.PROVIDERS, {"aynaott": lambda **_: fake_result}):
            response = await self.client.post(
                "/api/scrape",
                json={"provider": "aynaott"},
                headers=self.csrf_headers,
                auth=self.auth,
            )
            self.assertEqual(response.status_code, 202)
            job_id = response.json()["id"]
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                job_response = await self.client.get(f"/api/jobs/{job_id}", auth=self.auth)
                if job_response.json()["status"] != "queued" and job_response.json()["status"] != "running":
                    break
                await asyncio.sleep(0.01)

        self.assertEqual(job_response.status_code, 200)
        self.assertEqual(job_response.json()["status"], "completed")
        self.assertTrue((self.data_dir / "aynaott.json").is_file())
        unauthorized_download = await self.client.get("/api/catalogues/aynaott/download")
        authorized_download = await self.client.get("/api/catalogues/aynaott/download", auth=self.auth)
        self.assertEqual(unauthorized_download.status_code, 401)
        self.assertEqual(authorized_download.status_code, 200)
        self.assertIn("attachment", authorized_download.headers["content-disposition"])
        self.assertIn("private, no-store", authorized_download.headers["cache-control"])

    async def test_sm_iptv_scrape_is_selectable_from_dashboard(self) -> None:
        fake_result = {
            "provider": "sm_iptv",
            "complete": True,
            "channel_count": 1,
            "failure_count": 0,
            "channels": [{
                "name": "Owned Stream",
                "path": "/owned-stream/index.m3u8",
                "m3u8": "https://streams.example/live.m3u8",
                "all_urls": ["https://streams.example/live.m3u8"],
                "provider": "sm_iptv",
            }],
            "failures": [],
        }
        with patch.dict(web.PROVIDERS, {"sm_iptv": lambda: fake_result}):
            response = await self.client.post(
                "/api/scrape",
                json={"provider": "sm_iptv"},
                headers=self.csrf_headers,
                auth=self.auth,
            )
            self.assertEqual(response.status_code, 202)
            job_id = response.json()["id"]
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                job_response = await self.client.get(f"/api/jobs/{job_id}", auth=self.auth)
                if job_response.json()["status"] not in {"queued", "running"}:
                    break
                await asyncio.sleep(0.01)

        self.assertEqual(job_response.json()["status"], "completed")
        self.assertTrue((self.data_dir / "sm_iptv.json").is_file())
        merged_path = self.data_dir / "merged_channels.json"
        merged = json.loads(merged_path.read_text(encoding="utf-8"))
        self.assertEqual(merged["channel_count"], 1)
        self.assertEqual(merged["channels"][0]["sources"][0]["provider"], "sm_iptv")
        self.assertFalse(merged["complete"])

        status = await self.client.get("/api/status", auth=self.auth)
        merged_summary = next(
            item for item in status.json()["providers"] if item["provider"] == "merged"
        )
        self.assertEqual(merged_summary["channel_count"], 1)
        download = await self.client.get(
            "/api/catalogues/merged/download",
            auth=self.auth,
        )
        self.assertEqual(download.status_code, 200)
        self.assertIn("merged_channels.json", download.headers["content-disposition"])

    async def test_small_jagobd_scrape_keeps_existing_catalogue(self) -> None:
        existing_catalogue = {"channels": [{"name": f"Channel {index}"} for index in range(20)]}
        catalogue_path = self.data_dir / "jagobd.json"
        catalogue_path.write_text(json.dumps(existing_catalogue), encoding="utf-8")
        incomplete_result = {
            "provider": "jagobd",
            "complete": False,
            "channel_count": 0,
            "failure_count": 112,
            "channels": [],
            "failures": [{"reason": "unsupported-player"} for _ in range(112)],
        }
        with patch.dict(web.PROVIDERS, {"jagobd": lambda **_: incomplete_result}):
            response = await self.client.post(
                "/api/scrape",
                json={"provider": "jagobd"},
                headers=self.csrf_headers,
                auth=self.auth,
            )
            job_id = response.json()["id"]
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                job_response = await self.client.get(f"/api/jobs/{job_id}", auth=self.auth)
                if job_response.json()["status"] not in {"queued", "running"}:
                    break
                await asyncio.sleep(0.01)

        self.assertEqual(response.status_code, 202)
        self.assertEqual(job_response.json()["providers"]["jagobd"]["status"], "partial")
        self.assertEqual(job_response.json()["providers"]["jagobd"]["channel_count"], 20)
        self.assertIn("Kept previous catalogue", job_response.json()["providers"]["jagobd"]["message"])
        saved_catalogue = json.loads(catalogue_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_catalogue["channels"], existing_catalogue["channels"])
        self.assertEqual(saved_catalogue["channel_count"], 20)
        self.assertFalse(saved_catalogue["complete"])

    async def test_jagobd_json_is_updated_after_each_page(self) -> None:
        page_updates = []
        first_channel = {
            "name": "Channel One",
            "page_url": "https://www.jagobd.com/channel-one/",
            "m3u8": "https://app24.jagobd.com.bd/channel-one.stream/playlist.m3u8",
            "provider": "jagobd",
        }
        second_channel = {
            "name": "Channel Two",
            "page_url": "https://www.jagobd.com/channel-two/",
            "m3u8": "https://app24.jagobd.com.bd/channel-two.stream/playlist.m3u8",
            "provider": "jagobd",
        }

        def fake_scrape(*, max_pages: int, on_page):
            first = {
                "provider": "jagobd",
                "complete": False,
                "channel_count": 1,
                "failure_count": 0,
                "channels": [first_channel],
                "failures": [],
                "pages_processed": 1,
                "total_pages": 2,
            }
            on_page(first, 1, 2)
            saved_after_first = json.loads((self.data_dir / "jagobd.json").read_text(encoding="utf-8"))
            page_updates.append((saved_after_first["channel_count"], saved_after_first["pages_processed"]))

            final = {
                **first,
                "complete": True,
                "channel_count": 2,
                "channels": [first_channel, second_channel],
                "pages_processed": 2,
            }
            on_page(final, 2, 2)
            saved_after_second = json.loads((self.data_dir / "jagobd.json").read_text(encoding="utf-8"))
            page_updates.append((saved_after_second["channel_count"], saved_after_second["pages_processed"]))
            return final

        with patch.dict(web.PROVIDERS, {"jagobd": fake_scrape}):
            response = await self.client.post(
                "/api/scrape",
                json={"provider": "jagobd", "max_pages": 2},
                headers=self.csrf_headers,
                auth=self.auth,
            )
            job_id = response.json()["id"]
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                job_response = await self.client.get(f"/api/jobs/{job_id}", auth=self.auth)
                if job_response.json()["status"] not in {"queued", "running"}:
                    break
                await asyncio.sleep(0.01)

        provider_job = job_response.json()["providers"]["jagobd"]
        self.assertEqual(response.status_code, 202)
        self.assertEqual(page_updates, [(1, 1), (2, 2)])
        self.assertEqual(provider_job["status"], "completed")
        self.assertEqual(provider_job["pages_processed"], 2)
        self.assertEqual(provider_job["total_pages"], 2)


if __name__ == "__main__":
    unittest.main()
