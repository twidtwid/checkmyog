"""Metadata and media parsing with in-memory crawler responses."""
import struct
import unittest
from pathlib import Path
from unittest.mock import patch

import server


class Metadata(unittest.TestCase):
    def test_entity_decoding_whitespace_case_and_empty_tags(self):
        parser = server.Meta()
        parser.feed('''<TITLE>Fish &amp; Chips</TITLE>
            <META PROPERTY=" OG:TITLE " CONTENT=" ">
            <meta property="og:title" content=" A &amp; B ">
            <meta property="og:title" content="Second">
            <meta name="twitter:description">
            <script>const tag = '<meta property="og:video" content="fake">'</script>''')
        self.assertEqual(parser.title, "Fish & Chips")
        self.assertEqual(parser.tags, [("og:title", ""), ("og:title", "A & B"), ("og:title", "Second")])
        self.assertEqual(server.first(parser.tags, "og:title"), "A & B")

    def test_image_alias_and_icon_resolve_against_redirect_destination(self):
        page = b'''<title>Page title</title><meta name="description" content="About">
            <meta name="twitter:image" content="other.jpg">
            <meta property="og:image:url" content="../card.png?a=1&amp;b=2">
            <link rel="ICON" href="/logo.ico"><link rel="apple-touch-icon" href="icon.png">'''
        final = "https://example.org/posts/one/"
        image = "https://example.org/posts/card.png?a=1&b=2"
        with patch("server.fetch", side_effect=[(final, 200, {}, page, False)] * 2
                   + [(image, 404, {}, b"", False)]) as fetch:
            result = server.inspect("example.org")
        self.assertEqual(result["card"]["title"], "Page title")
        self.assertEqual(result["card"]["description"], "About")
        self.assertEqual(result["card"]["image"], image)
        self.assertEqual(result["card"]["icon"], final + "icon.png")
        self.assertEqual(fetch.call_args.args[0], image)
        self.assertEqual(result["card"]["og_tags"], 2)
        self.assertNotIn("Facebook crawler sees og:image too", result["summary"]["checks_failed"])

    def test_facebook_needs_a_video_url_not_a_mention(self):
        url = "https://example.org/"
        page = b'<meta property="og:video" content="/clip.mp4">'
        for fb, visible in ((b'<!-- og:video --><meta property="og:video:type" content="video/mp4">', False),
                            (b'<meta name="OG:VIDEO:URL" content="/clip.mp4">', True)):
            replies = [(url, 200, {}, body, False) for body in (page, fb, b"", b"")]
            with self.subTest(fb=fb), patch("server.fetch", side_effect=replies), patch("server.probe", return_value={}):
                result = server.inspect(url)
                self.assertEqual(next(c["ok"] for c in result["checks"] if c["key"] == "fb"), visible)

    def test_bad_poster_is_reported_without_aborting_inspection(self):
        url = "https://example.org/"
        page = b'<meta property="og:image" content="card.gif">'
        replies = [(url, 200, {}, page, False)] * 2 + [(url, 200, {"content-type": "image/gif"}, b"GIF89a", False)]
        with patch("server.fetch", side_effect=replies):
            result = server.inspect(url)
        self.assertEqual(result["poster"], {})
        self.assertIn("Fallback: poster size readable", result["summary"]["checks_failed"])


class VideoReport(unittest.TestCase):
    """Use the bundled page and files, replacing only the network and ffprobe."""

    def setUp(self):
        public = Path(server.ROOT)
        self.url = "https://example.org/"
        self.page = (public / "index.html").read_bytes().replace(b"{{PUBLIC_URL}}", b"https://example.org")
        self.clip = (public / "og.mp4").read_bytes()
        self.image = (public / "og.png").read_bytes()
        self.probe = self.enterContext(patch("server.probe", return_value={
            "streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
                         "width": 1200, "height": 630, "r_frame_rate": "30/1"}],
            "format": {"duration": "6.0"},
        }))

    def inspect(self, *, partial=False, range_code=206):
        def fetch(url, ua, *, cap=server.HTML_CAP, rng=None):
            if url == self.url:
                return url, 200, {"content-type": "text/html"}, self.page, False
            if url.startswith(self.url + "og.png"):
                return url, 200, {"content-type": "image/png"}, self.image, False
            self.assertTrue(url.startswith(self.url + "og.mp4"))
            if rng:
                self.assertEqual(rng, "bytes=0-1023")
                return url, range_code, {}, self.clip[:1024], False
            self.assertEqual(cap, server.VIDEO_CAP)
            return url, 200, {"content-type": "video/mp4"}, self.clip, partial

        with patch("server.fetch", side_effect=fetch):
            return server.inspect(self.url)

    def test_sample_card_passes_and_is_playable(self):
        result = self.inspect()
        self.probe.assert_called_once_with(self.clip)
        self.assertEqual(result["summary"]["checks_failed"], [])
        self.assertEqual(result["summary"]["video_plays_in"], ["iMessage", "Discord"])
        self.assertIn("Video plays in: iMessage, Discord", server.to_markdown(result))

    def test_truncated_video_skips_probe_and_uses_poster(self):
        result = self.inspect(partial=True)
        self.probe.assert_not_called()
        self.assertEqual(result["summary"]["video_plays_in"], [])
        self.assertEqual(result["summary"]["everywhere_else"], "poster")

    def test_ignored_range_request_fails_playback(self):
        result = self.inspect(range_code=200)
        self.assertEqual(result["summary"]["video_plays_in"], [])
        self.assertEqual(result["summary"]["checks_failed"], ["Range requests work (206)"])


class MediaHeaders(unittest.TestCase):
    def test_incomplete_headers_and_zero_dimensions_are_unreadable(self):
        for data in (b"GIF87a", b"GIF89a" + struct.pack("<HH", 640, 0),
                     b"\x89PNG\r\n\x1a\n" + bytes(16),
                     b"RIFF0000WEBPVP8X", b"RIFF0000WEBPVP8 ", b"RIFF0000WEBPVP8L"):
            with self.subTest(data=data):
                self.assertIsNone(server.image_size(data))

    def test_lossy_and_lossless_webp_dimensions(self):
        prefix = b"RIFF0000WEBP"
        vp8 = prefix + b"VP8 " + bytes(10) + struct.pack("<HH", 1200 | 0x8000, 630)
        vp8l = prefix + b"VP8L" + bytes(4) + b"\x2f" + struct.pack("<I", 1199 | (629 << 14))
        for data in (vp8, vp8l):
            self.assertEqual(server.image_size(data), ("webp", 1200, 630))

    def test_mp4_extended_box_size_and_terminal_box(self):
        header = struct.pack(">I4sQ", 1, b"moov", 16)
        media = struct.pack(">I4s", 0, b"mdat")
        self.assertEqual(server.mp4_boxes(header + media + header), ["moov", "mdat"])
        self.assertEqual(server.mp4_boxes(header[:7]), [])
