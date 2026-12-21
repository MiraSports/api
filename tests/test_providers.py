from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stream_control import providers, storage
from stream_control.storage import (
    CatalogueSafetyError,
    build_merged_catalogue,
    previous_jagobd_channel_count,
    save_provider_json,
)


class ProviderParsingTests(unittest.TestCase):
    def test_fetch_uses_requested_user_agent(self) -> None:
        class FakeResponse:
            headers: dict[str, str] = {}

            def __enter__(self) -> FakeResponse:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self, _: int) -> bytes:
                return b"ok"

        class FakeOpener:
            def __init__(self) -> None:
                self.request = None

            def open(self, request: object, timeout: float) -> FakeResponse:
                self.request = request
                return FakeResponse()

        opener = FakeOpener()
        with patch.object(providers.urllib.request, "build_opener", return_value=opener):
            providers._fetch(
                "https://www.jagobd.com/",
                allowed_hosts={"www.jagobd.com"},
                user_agent=providers.JAGO_USER_AGENT,
            )

        self.assertIsNotNone(opener.request)
        self.assertEqual(opener.request.get_header("User-agent"), providers.JAGO_USER_AGENT)

    def test_allowlisted_redirects_reject_unlisted_hosts(self) -> None:
        handler = providers._AllowlistedRedirect({"media.example"})
        request = providers.urllib.request.Request("https://media.example/live.m3u8")
        allowed = handler.redirect_request(
            request,
            None,
            302,
            "Found",
            {},
            "https://media.example/alternate.m3u8",
        )
        blocked = handler.redirect_request(
            request,
            None,
            302,
            "Found",
            {},
            "https://outside.example/alternate.m3u8",
        )

        self.assertEqual(allowed.full_url, "https://media.example/alternate.m3u8")
        self.assertIsNone(blocked)

    def test_aynaott_nested_records_extract_unique_https_playlists(self) -> None:
        data = {
            "records": [
                {"title": "Channel One", "stream": {"url": "https://edge.example/live/index.m3u8"}},
                {"name": "Channel Two", "items": ["https://edge.example/live/index.m3u8?quality=1"]},
                {"name": "Bad", "url": "http://localhost/private/index.m3u8"},
            ]
        }

        result = providers._extract_aynaott_records(data)

        self.assertEqual(
            result,
            [
                {"name": "Channel One", "m3u8": "https://edge.example/live/index.m3u8"},
                {"name": "Channel Two", "m3u8": "https://edge.example/live/index.m3u8?quality=1"},
            ],
        )

    def test_itcnbd_cards_drop_query_tokens_and_deduplicate(self) -> None:
        parser = providers._ItcnbdCardParser()
        parser.feed(
            '<div class="channel-card" data-title="News &amp; More" '
            'data-link="https://s1.itcnbd.live/news/index.m3u8?token=private"></div>'
            '<div class="channel-card" data-title="Invalid" '
            'data-link="https://example.com/news/index.m3u8"></div>'
        )

        self.assertEqual(parser.cards, [{
            "name": "News & More",
            "m3u8": "https://s1.itcnbd.live/news/index.m3u8",
        }])

    def test_sm_iptv_m3u_parses_hls_and_query_based_stream_urls(self) -> None:
        content = (
            "#EXTM3U\n"
            '#EXTINF:-1 tvg-id="news" tvg-name="News &amp; More",Display Name\n'
            "https://streams.gpcdn.net/news/index.m3u8\n"
            '#EXTINF:-1 tvg-name="Special Channel",Special Channel\n'
            "https://special.sm-monirul.top/live.php?id=channel&sm=.m3u8\n"
            '#EXTINF:-1 tvg-name="Duplicate",Duplicate\n'
            "https://streams.gpcdn.net/news/index.m3u8\n"
            '#EXTINF:-1 tvg-name="Unapproved",Unapproved\n'
            "https://outside.example/live/index.m3u8\n"
            '#EXTINF:-1 tvg-name="Insecure",Insecure\n'
            "http://streams.gpcdn.net/insecure/index.m3u8\n"
        )

        channels, failures = providers._parse_sm_iptv_playlist(
            content,
            {"streams.gpcdn.net", "special.sm-monirul.top"},
        )

        self.assertEqual(
            channels,
            [
                {
                    "name": "News & More",
                    "m3u8": "https://streams.gpcdn.net/news/index.m3u8",
                    "tvg_id": "news",
                },
                {
                    "name": "Special Channel",
                    "m3u8": "https://special.sm-monirul.top/live.php?id=channel&sm=.m3u8",
                },
            ],
        )
        self.assertEqual(len(failures), 2)

    def test_scrape_sm_iptv_fetches_fixed_github_playlist_and_builds_channel_paths(self) -> None:
        content = (
            "#EXTM3U\n"
            '#EXTINF:-1 tvg-id="news" tvg-name="News",News\n'
            "https://drk6xq0vhn.gpcdn.net/hls/news.m3u8\n"
        ).encode()
        with patch.object(providers, "_fetch", return_value=(content, {})) as fetch:
            result = providers.scrape_sm_iptv()

        self.assertEqual(result["provider"], "sm_iptv")
        self.assertEqual(result["channel_count"], 1)
        self.assertTrue(result["complete"])
        self.assertEqual(result["source_url"], providers.SM_IPTV_M3U_URL)
        self.assertEqual(result["channels"][0]["path"], "/news/index.m3u8")
        self.assertEqual(result["channels"][0]["provider"], "sm_iptv")
        self.assertEqual(
            fetch.call_args.kwargs["allowed_hosts"],
            {"raw.githubusercontent.com"},
        )

    def test_jagobd_player_playlist_url_is_host_and_path_restricted(self) -> None:
        embed = """
        <div id="tail">/sports.stream/playlist.m3u8?wmsAuthSign=sample-signature</div>
        <script>
        var tail = [];
        function build() {
          return (["https://app24.jagobd.com.bd"].join("") +
            tail.join("") + document.getElementById("tail").innerHTML)
        }
        player.src(build());
        </script>
        """

        result = providers._extract_jagobd_playlist(embed)

        self.assertEqual(
            result,
            "https://app24.jagobd.com.bd/sports.stream/playlist.m3u8?wmsAuthSign=sample-signature",
        )
        self.assertIsNone(providers._jagobd_playlist_url("https://other.example/playlist.m3u8"))

    def test_jagobd_playlist_accepts_one_opaque_path_prefix(self) -> None:
        playlist = (
            "https://static.jagobd.com.bd/opaque-signed-prefix/channeli.stream/"
            "playlist.m3u8?wmsAuthSign=sample-signature"
        )

        result = providers._jagobd_playlist_url(playlist)

        self.assertEqual(
            result,
            "https://app24.jagobd.com.bd/opaque-signed-prefix/channeli.stream/"
            "playlist.m3u8?wmsAuthSign=sample-signature",
        )
        self.assertIsNone(
            providers._jagobd_playlist_url(
                "https://static.jagobd.com.bd/one/two/channeli.stream/playlist.m3u8"
            )
        )

    def test_aynaott_pagination_must_finish_before_returning(self) -> None:
        responses = [
            {"records": [{"name": "One", "url": "https://one.example/live.m3u8"}],
             "pagination": {"has_more": True}},
            {"records": [{"name": "Two", "url": "https://two.example/live.m3u8"}],
             "pagination": {"has_more": False}},
        ]

        with patch.object(providers, "_fetch", side_effect=[(json.dumps(item).encode(), {}) for item in responses]) as fetch:
            result = providers.scrape_aynaott(max_pages=2)

        self.assertEqual(result["channel_count"], 2)
        self.assertTrue(result["complete"])
        self.assertEqual(fetch.call_count, 2)

    def test_incomplete_aynaott_catalogue_is_not_returned_as_complete(self) -> None:
        response = {"records": [], "pagination": {"has_more": True}}
        with patch.object(providers, "_fetch", return_value=(json.dumps(response).encode(), {})):
            with self.assertRaises(providers.IncompleteCatalogueError):
                providers.scrape_aynaott(max_pages=1)

    def test_jagobd_follows_all_reported_pages(self) -> None:
        category = [{"id": 7, "slug": "bangla-channel"}]
        page_responses = []
        for page in range(1, 4):
            posts = [{
                "link": f"https://www.jagobd.com/channel-{page}/",
                "title": {"rendered": f"Channel {page}"},
            }]
            page_responses.append((json.dumps(posts).encode(), {"X-WP-TotalPages": "3"}))
        scraped_channels = [
            {
                "name": f"Channel {page}",
                "page_url": f"https://www.jagobd.com/channel-{page}/",
                "m3u8": f"https://app24.jagobd.com.bd/channel-{page}.stream/playlist.m3u8",
                "all_urls": [f"https://app24.jagobd.com.bd/channel-{page}.stream/playlist.m3u8"],
                "provider": "jagobd",
            }
            for page in range(1, 4)
        ]
        with (
            patch.object(
                providers,
                "_fetch",
                side_effect=[(json.dumps(category).encode(), {}), *page_responses],
            ) as fetch,
            patch.object(providers, "_scrape_jagobd_channel", side_effect=scraped_channels),
        ):
            result = providers.scrape_jagobd(max_pages=4)

        self.assertEqual(fetch.call_count, 4)
        self.assertEqual(result["channel_count"], 3)
        self.assertTrue(result["complete"])

    def test_jagobd_reports_each_page_before_fetching_the_next(self) -> None:
        category = [{"id": 7, "slug": "bangla-channel"}]
        page_responses = [
            ([{
                "link": "https://www.jagobd.com/channel-one/",
                "title": {"rendered": "Channel One"},
            }], {"X-WP-TotalPages": "2"}),
            ([{
                "link": "https://www.jagobd.com/channel-two/",
                "title": {"rendered": "Channel Two"},
            }], {"X-WP-TotalPages": "2"}),
        ]
        scraped_channels = [
            {
                "name": f"Channel {name}",
                "page_url": f"https://www.jagobd.com/channel-{name.lower()}/",
                "m3u8": f"https://app24.jagobd.com.bd/{name.lower()}.stream/playlist.m3u8",
                "all_urls": [f"https://app24.jagobd.com.bd/{name.lower()}.stream/playlist.m3u8"],
                "provider": "jagobd",
            }
            for name in ("One", "Two")
        ]
        page_snapshots = []

        def on_page(snapshot: dict, page: int, total_pages: int | None) -> None:
            page_snapshots.append((page, snapshot["channel_count"], snapshot["complete"]))
            if page == 1:
                self.assertEqual(fetch.call_count, 2)

        with (
            patch.object(
                providers,
                "_fetch",
                side_effect=[
                    (json.dumps(category).encode(), {}),
                    *[(json.dumps(posts).encode(), headers) for posts, headers in page_responses],
                ],
            ) as fetch,
            patch.object(providers, "_scrape_jagobd_channel", side_effect=scraped_channels),
        ):
            result = providers.scrape_jagobd(max_pages=2, on_page=on_page)

        self.assertEqual(page_snapshots, [(1, 1, False), (2, 2, True)])
        self.assertEqual(result["pages_processed"], 2)
        self.assertEqual(result["total_pages"], 2)
        self.assertTrue(result["complete"])

    def test_provider_json_is_written_atomically_with_metadata(self) -> None:
        result = providers._result("itcnbd", [{"name": "One", "m3u8": "https://s1.itcnbd.live/one.m3u8"}])
        with TemporaryDirectory() as directory:
            path = save_provider_json(Path(directory), "itcnbd", result)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["provider"], "itcnbd")
            self.assertEqual(saved["channel_count"], 1)
            self.assertTrue(saved["scraped_at"])
            self.assertFalse((Path(directory) / ".itcnbd.json.tmp").exists())

    def test_merged_catalogue_groups_only_normalized_names_and_keeps_each_source(self) -> None:
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            source_data = {
                "aynaott": {
                    "complete": True,
                    "channels": [
                        {
                            "name": "Channel I",
                            "path": "/channel-i/index.m3u8",
                            "m3u8": "https://ayna.example/channel-i.m3u8",
                        },
                        {
                            "name": "Channel I HD",
                            "m3u8": "https://ayna.example/channel-i-hd.m3u8",
                        },
                    ],
                },
                "jagobd": {
                    "complete": False,
                    "failure_count": 1,
                    "channels": [{
                        "name": "channel-i!",
                        "path": "/channel-i/index.m3u8",
                        "m3u8": "https://jago.example/channel-i.m3u8",
                    }],
                },
                "sm_iptv": {
                    "complete": True,
                    "channels": [{
                        "name": "CHANNEL I",
                        "path": "/channel-i/index.m3u8",
                        "m3u8": "https://sm.example/channel-i.m3u8",
                        "tvg_id": "channel-i",
                    }],
                },
            }
            for provider, document in source_data.items():
                (output_dir / f"{provider}.json").write_text(
                    json.dumps(document),
                    encoding="utf-8",
                )

            path = build_merged_catalogue(output_dir)
            merged = json.loads(path.read_text(encoding="utf-8"))
            grouped = next(channel for channel in merged["channels"] if channel["key"] == "channeli")

            self.assertEqual(merged["provider"], "merged")
            self.assertEqual(merged["channel_count"], 2)
            self.assertEqual(merged["source_count"], 4)
            self.assertFalse(merged["complete"])
            self.assertEqual(grouped["path"], "/channeli/index.m3u8")
            self.assertEqual(
                grouped["providers"],
                ["aynaott", "jagobd", "sm_iptv"],
            )
            self.assertEqual(
                [source["url"] for source in grouped["sources"]],
                [
                    "https://ayna.example/channel-i.m3u8",
                    "https://jago.example/channel-i.m3u8",
                    "https://sm.example/channel-i.m3u8",
                ],
            )
            self.assertEqual(grouped["sources"][-1]["tvg_id"], "channel-i")
            self.assertFalse((output_dir / ".merged_channels.json.tmp").exists())

    def test_merged_catalogue_preserves_previous_file_if_a_source_is_invalid(self) -> None:
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            destination = output_dir / "merged_channels.json"
            destination.write_text('{"provider":"previous"}', encoding="utf-8")
            (output_dir / "aynaott.json").write_text("not json", encoding="utf-8")

            with self.assertRaises(CatalogueSafetyError):
                build_merged_catalogue(output_dir)

            self.assertEqual(
                json.loads(destination.read_text(encoding="utf-8")),
                {"provider": "previous"},
            )

    def test_merged_catalogue_uses_researched_aliases_and_keeps_evidence(self) -> None:
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            alias_file = output_dir / "channel_aliases.json"
            alias_file.write_text(
                json.dumps([{
                    "canonical": "GTV",
                    "aliases": ["Gazi TV", "Gazi Television"],
                    "evidence": ["https://example.org/gtv-identity"],
                }]),
                encoding="utf-8",
            )
            source_names = {
                "aynaott": "Gazi TV",
                "jagobd": "Gazi Television",
                "sm_iptv": "GTV",
            }
            for provider, name in source_names.items():
                (output_dir / f"{provider}.json").write_text(
                    json.dumps({
                        "complete": True,
                        "channels": [{
                            "name": name,
                            "m3u8": f"https://{provider}.example/live.m3u8",
                        }],
                    }),
                    encoding="utf-8",
                )

            with patch.object(storage, "CHANNEL_ALIAS_FILE", alias_file):
                path = storage.build_merged_catalogue(output_dir)

            merged = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(merged["channel_count"], 1)
            self.assertEqual(merged["channels"][0]["name"], "GTV")
            self.assertEqual(
                merged["channels"][0]["aliases"],
                ["Gazi Television", "Gazi TV"],
            )
            self.assertEqual(
                merged["channels"][0]["identity_evidence"],
                ["https://example.org/gtv-identity"],
            )
            self.assertEqual(len(merged["channels"][0]["sources"]), 3)

    def test_quality_aliases_merge_but_keep_quality_and_numbered_channel_variants(self) -> None:
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            alias_file = output_dir / "channel_aliases.json"
            alias_file.write_text(
                json.dumps([{
                    "canonical": "Channel 1",
                    "aliases": ["Channel 1 HD"],
                    "evidence": ["https://example.org/channel-one"],
                    "quality_variants": True,
                }]),
                encoding="utf-8",
            )
            source_data = {
                "aynaott": ["Channel 1", "Channel S BD"],
                "jagobd": ["Channel 1", "Sony Sports Ten 2 HD", "Channel S UK"],
                "sm_iptv": ["Channel 1 HD", "Sony Sports Ten 1 HD", "Channel S HD"],
            }
            for provider, names in source_data.items():
                (output_dir / f"{provider}.json").write_text(
                    json.dumps({
                        "complete": True,
                        "channels": [{
                            "name": name,
                            "m3u8": f"https://{provider}.example/{index}.m3u8",
                        } for index, name in enumerate(names)],
                    }),
                    encoding="utf-8",
                )

            with patch.object(storage, "CHANNEL_ALIAS_FILE", alias_file):
                path = storage.build_merged_catalogue(output_dir)

            merged = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(merged["channel_count"], 6)
            channel_one = next(channel for channel in merged["channels"] if channel["name"] == "Channel 1")
            self.assertEqual(
                [source.get("variant") for source in channel_one["sources"]],
                [None, None, "HD"],
            )
            numbered = {
                channel["name"]
                for channel in merged["channels"]
                if channel["name"].startswith("Sony Sports Ten")
            }
            self.assertEqual(numbered, {"Sony Sports Ten 1 HD", "Sony Sports Ten 2 HD"})
            regional = {
                channel["name"]
                for channel in merged["channels"]
                if channel["name"].startswith("Channel S")
            }
            self.assertEqual(regional, {"Channel S BD", "Channel S HD", "Channel S UK"})

    def test_bangla_tv_and_bangla_tv_hd_merge_as_quality_variants(self) -> None:
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            provider_channels = {
                "aynaott": {
                    "name": "Bangla TV",
                    "m3u8": "https://aynaott.example/bangla-tv.m3u8",
                },
                "jagobd": None,
                "sm_iptv": {
                    "name": "Bangla TV HD",
                    "m3u8": "https://sm-iptv.example/bangla-tv-hd.m3u8",
                },
            }
            for provider, channel in provider_channels.items():
                (output_dir / f"{provider}.json").write_text(
                    json.dumps({
                        "complete": True,
                        "channels": [channel] if channel else [],
                    }),
                    encoding="utf-8",
                )

            merged_path = storage.build_merged_catalogue(output_dir)
            merged = json.loads(merged_path.read_text(encoding="utf-8"))

        self.assertEqual(merged["channel_count"], 1)
        channel = merged["channels"][0]
        self.assertEqual(channel["name"], "Bangla TV")
        self.assertEqual(channel["path"], "/banglatv/index.m3u8")
        self.assertEqual(
            [(source["provider"], source.get("variant")) for source in channel["sources"]],
            [("aynaott", None), ("sm_iptv", "HD")],
        )

    def test_ekushey_tv_and_etv_merge_as_one_channel(self) -> None:
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            provider_channels = {
                "aynaott": {
                    "name": "ETV",
                    "m3u8": "https://aynaott.example/etv.m3u8",
                },
                "jagobd": {
                    "name": "Ekushey TV",
                    "m3u8": "https://jagobd.example/ekushey.m3u8",
                },
                "sm_iptv": None,
            }
            for provider, channel in provider_channels.items():
                (output_dir / f"{provider}.json").write_text(
                    json.dumps({
                        "complete": True,
                        "channels": [channel] if channel else [],
                    }),
                    encoding="utf-8",
                )

            merged_path = storage.build_merged_catalogue(output_dir)
            merged = json.loads(merged_path.read_text(encoding="utf-8"))

        self.assertEqual(merged["channel_count"], 1)
        channel = merged["channels"][0]
        self.assertEqual(channel["name"], "Ekushey TV")
        self.assertEqual(channel["path"], "/ekusheytv/index.m3u8")
        self.assertEqual(channel["aliases"], ["ETV"])
        self.assertEqual(
            [source["provider"] for source in channel["sources"]],
            ["aynaott", "jagobd"],
        )

    def test_previous_jagobd_catalogue_is_preserved_below_half_threshold(self) -> None:
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            (output_dir / "jagobd.json").write_text(
                json.dumps({"channels": [{} for _ in range(20)]}),
                encoding="utf-8",
            )

            self.assertEqual(previous_jagobd_channel_count(output_dir, 9), 20)
            self.assertIsNone(previous_jagobd_channel_count(output_dir, 10))


if __name__ == "__main__":
    unittest.main()
