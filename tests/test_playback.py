from __future__ import annotations

import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from stream_control import playback


class PlaybackUrlTests(unittest.TestCase):
    def test_upstream_url_is_limited_to_catalogue_host_and_drops_fragment(self) -> None:
        result = playback.validate_upstream_url(
            "https://media.example/live.m3u8?token=valid#fragment",
            {"media.example"},
        )
        self.assertEqual(result, "https://media.example/live.m3u8?token=valid")

    def test_upstream_url_rejects_hosts_outside_catalogue(self) -> None:
        with self.assertRaises(playback.PlaybackError):
            playback.validate_upstream_url(
                "https://outside.example/segment.ts",
                {"media.example"},
            )

    def test_hls_probe_accepts_only_a_valid_playlist_from_the_catalogue_host(self) -> None:
        body = b"\xef\xbb\xbf#EXTM3U\n#EXTINF:6,\nsegment.ts\n"
        with patch.object(playback, "_fetch", return_value=(body, {})) as fetch:
            playback.probe_hls_playlist(
                "https://media.example/live.m3u8",
                {"media.example"},
                "https://media.example/",
            )

        self.assertEqual(fetch.call_args.kwargs["allowed_hosts"], {"media.example"})
        self.assertEqual(fetch.call_args.kwargs["referer"], "https://media.example/")
        self.assertTrue(fetch.call_args.kwargs["allow_redirects"])

    def test_hls_probe_rejects_non_playlist_responses(self) -> None:
        with (
            patch.object(playback, "_fetch", return_value=(b"<html>not HLS</html>", {})),
            self.assertRaisesRegex(playback.PlaybackError, "valid HLS playlist"),
        ):
            playback.probe_hls_playlist(
                "https://media.example/live.m3u8",
                {"media.example"},
            )

    def test_hls_master_variants_keep_upstream_metadata_and_resolve_relative_urls(self) -> None:
        content = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:4\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=7900000,AVERAGE-BANDWIDTH=6320000,'
            'RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",CLOSED-CAPTIONS=NONE\n'
            "variants/1080/index.m3u8\n"
        )

        version, independent, variants = playback.parse_hls_variants(
            content,
            "https://media.example/live/master.m3u8",
            {"media.example"},
        )

        self.assertEqual(version, 4)
        self.assertFalse(independent)
        self.assertEqual(variants, [(
            '#EXT-X-STREAM-INF:BANDWIDTH=7900000,AVERAGE-BANDWIDTH=6320000,'
            'RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",CLOSED-CAPTIONS=NONE',
            "https://media.example/live/variants/1080/index.m3u8",
        )])

    def test_hls_master_variants_reject_unapproved_child_hosts(self) -> None:
        content = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000\nhttps://outside.example/live.m3u8\n"

        with self.assertRaisesRegex(playback.PlaybackError, "not allowed"):
            playback.parse_hls_variants(
                content,
                "https://media.example/master.m3u8",
                {"media.example"},
            )

    def test_hls_media_playlist_is_exposed_as_a_single_master_variant(self) -> None:
        version, independent, variants = playback.parse_hls_variants(
            "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nsegment.ts\n",
            "https://media.example/live/index.m3u8",
            {"media.example"},
        )

        self.assertEqual(version, 3)
        self.assertFalse(independent)
        self.assertEqual(variants, [(
            f"#EXT-X-STREAM-INF:BANDWIDTH={playback.DEFAULT_MEDIA_PLAYLIST_BANDWIDTH}",
            "https://media.example/live/index.m3u8",
        )])

    def test_itcnbd_refresh_keeps_only_the_fresh_token(self) -> None:
        response = {"url": "https://s1.itcnbd.live/live/index.m3u8?token=fresh"}
        with patch.object(playback, "_fetch", return_value=(json.dumps(response).encode(), {})) as fetch:
            result = playback.refresh_itcnbd_url(
                "https://s1.itcnbd.live/live/index.m3u8?token=stale&quality=hd",
                {"s1.itcnbd.live"},
            )

        query = parse_qs(urlsplit(result).query)
        self.assertEqual(query, {"token": ["fresh"], "quality": ["hd"]})
        self.assertEqual(fetch.call_args.kwargs["allowed_hosts"], {"itcnbd.live"})


if __name__ == "__main__":
    unittest.main()
