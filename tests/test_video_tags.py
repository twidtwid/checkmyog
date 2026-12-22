"""og:video and twitter:player handling: arrays, sources, formats and failures."""
import unittest
from pathlib import Path
from unittest.mock import patch

import server

URL = "https://example.org/post/"
PUBLIC = Path(server.ROOT)
CLIP, IMAGE = (PUBLIC / "og.mp4").read_bytes(), (PUBLIC / "og.png").read_bytes()
POSTER = '<meta property="og:image" content="https://example.org/p.png">'


def meta(**tags):
    return "".join(f'<meta property="{k.replace("__", ":")}" content="{v}">' for k, v in tags.items())


def inspect(page, *, ctype="video/mp4", codec="h264", duration="6.0", video_error=None, fetched=None):
    def fetch(url, ua, *, cap=server.HTML_CAP, rng=None):
        if url == URL:
            return url, 200, {"content-type": "text/html"}, page.encode(), False
        if url.endswith(".png"):
            return url, 200, {"content-type": "image/png"}, IMAGE, False
        if fetched is not None:
            fetched.append(url)
        if video_error:
            raise video_error
        return url, 206 if rng else 200, {"content-type": ctype}, CLIP[:1024] if rng else CLIP, False

    facts = {"streams": [{"codec_type": "video", "codec_name": codec, "pix_fmt": "yuv420p", "width": 1200, "height": 630}],
             "format": {"duration": duration}}
    with patch("server.fetch", side_effect=fetch), patch("server.probe", return_value=facts):
        return server.inspect(URL)


def row(result, prefix):
    return next((c for c in result["checks"] if c["label"].startswith(prefix)), None)


class Groups(unittest.TestCase):
    def groups(self, page):
        parser = server.Meta()
        parser.feed(page)
        return server.media_groups(parser.tags, "og:image")

    def test_ogp_me_array_example(self):
        """The three-image example in ogp.me's Arrays section."""
        self.assertEqual(self.groups(
            '<meta property="og:image" content="rock.jpg"><meta property="og:image:width" content="300">'
            '<meta property="og:image:height" content="300"><meta property="og:image" content="rock2.jpg">'
            '<meta property="og:image" content="rock3.jpg"><meta property="og:image:height" content="1000">'),
            [{"root": "rock.jpg", "width": "300", "height": "300"}, {"root": "rock2.jpg"},
             {"root": "rock3.jpg", "height": "1000"}])

    def test_url_aliases_describe_one_item_until_they_repeat(self):
        self.assertEqual(self.groups(
            '<meta property="og:image:width" content="9"><meta property="og:image" content="a">'
            '<meta property="og:image:url" content="a"><meta property="og:image:secure_url" content="b">'
            '<meta property="og:image:url" content="c"><meta property="og:image:alt" content="C">'),
            [{"width": "9", "root": "a", "url": "a", "secure_url": "b"}, {"url": "c", "alt": "C"}])

    def test_the_same_item_printed_twice_is_one_item(self):
        tag = '<meta property="og:image" content="a"><meta property="og:image:width" content="5">'
        self.assertEqual(self.groups(tag + tag), [{"root": "a", "width": "5"}])

    def test_name_and_property_on_one_tag_both_count(self):
        parser = server.Meta()
        parser.feed('<meta name="twitter:title" property="og:title" content="T"><meta name="x" property="x" content="1">')
        self.assertEqual(parser.tags, [("og:title", "T"), ("twitter:title", "T"), ("x", "1")])


class VideoSources(unittest.TestCase):
    def test_first_video_wins_and_later_details_stay_with_their_own_item(self):
        r = inspect('<meta property="og:video" content="https://example.org/a.mp4">'
                    '<meta property="og:video" content="https://example.org/b.mp4">'
                    '<meta property="og:video:secure_url" content="https://example.org/b2.mp4">'
                    '<meta property="og:video:width" content="10">' + POSTER)
        self.assertEqual(r["card"]["video"], "https://example.org/a.mp4")
        self.assertEqual((r["card"]["video_count"], r["card"]["video_w"]), (2, None))
        self.assertIn("b2.mp4", row(r, "More than one og:video")["detail"])

    def test_player_stream_is_the_video_when_og_video_is_absent(self):
        page = meta(twitter__card="player", twitter__player="https://example.org/embed", twitter__player__width="1200",
                    twitter__player__height="630", twitter__player__stream="https://example.org/s.mp4",
                    twitter__player__stream__content_type="video/mp4") + POSTER
        r = inspect(page)
        self.assertEqual(r["card"]["video_source"], "twitter:player:stream")
        self.assertEqual(r["summary"]["video_plays_in"], ["iMessage", "Discord"])
        self.assertTrue(row(r, "twitter:player is an https")["ok"])
        self.assertIn("- twitter:player:stream: https://example.org/s.mp4", server.to_markdown(r))
        r = inspect(page + meta(og__video="https://example.org/a.mp4"))
        self.assertEqual((r["card"]["video"], r["card"]["video_source"]), ("https://example.org/a.mp4", "og:video"))

    def test_player_card_needs_https_player_and_pixel_size(self):
        r = inspect(meta(twitter__card="player", twitter__player="http://example.org/embed", twitter__player__width="100%") + POSTER)
        self.assertFalse(row(r, "twitter:player is an https")["ok"])
        self.assertFalse(row(r, "twitter:player:width")["ok"])
        r = inspect(meta(twitter__card="summary_large_image", twitter__player="https://example.org/embed") + POSTER)
        self.assertTrue(row(r, "twitter:player (unused)")["info"])
        self.assertIsNone(row(r, "twitter:player is an https"))

    def test_relative_video_url_fails_the_absolute_check(self):
        r = inspect(meta(og__video="/v.mp4") + POSTER)
        self.assertEqual(r["card"]["video"], "https://example.org/v.mp4")
        self.assertFalse(row(r, "Video URL is absolute https")["ok"])


class VideoFormats(unittest.TestCase):
    def test_missing_size_tags_and_long_clips_still_play(self):
        r = inspect(meta(og__video="https://example.org/v.mp4") + POSTER, duration="300")
        self.assertEqual(r["summary"]["video_plays_in"], ["iMessage", "Discord"])
        self.assertIn("Duration under 2:20", r["summary"]["checks_failed"])
        self.assertFalse(row(r, "og:video:width")["ok"])
        self.assertIsNone(row(r, "Real size"))

    def test_webm_plays_in_discord_only(self):
        r = inspect(meta(og__video="https://example.org/v.webm", og__video__type="video/webm") + POSTER,
                    ctype="video/webm", codec="vp9")
        self.assertEqual(r["summary"]["video_plays_in"], ["Discord"])
        self.assertIsNone(row(r, "Faststart"))
        self.assertTrue(row(r, "WebM codec")["ok"])

    def test_declared_type_discord_does_not_take(self):
        r = inspect(meta(og__video="https://example.org/v.mp4", og__video__type="video/ogg") + POSTER)
        self.assertEqual(r["summary"]["video_plays_in"], [])

    def test_player_page_and_flash_are_named_and_not_probed(self):
        for ctype, words in (("text/html; charset=utf-8", "player page"), ("application/x-shockwave-flash", "Flash")):
            fetched = []
            with self.subTest(ctype=ctype):
                r = inspect(meta(og__video="https://example.org/embed", og__video__type=ctype) + POSTER, ctype=ctype, fetched=fetched)
                self.assertIn(words, row(r, "Served as")["detail"])
                self.assertIn(words, row(r, "og:video:type")["detail"])
                self.assertEqual(r["summary"]["video_plays_in"], [])
                self.assertEqual((r["video"], len(fetched)), ({}, 1))
                self.assertIsNone(row(r, "H.264"))

    def test_unreachable_video_is_a_failed_check_not_an_error(self):
        for error in (server.Unusable("cannot resolve gone.example"), TimeoutError("timed out")):
            with self.subTest(error=error):
                r = inspect(meta(og__video="https://gone.example/v.mp4") + POSTER, video_error=error)
                self.assertIn(str(error), row(r, "Video answers 200")["detail"])
                self.assertEqual(r["summary"]["everywhere_else"], "poster")

    def test_malformed_video_url_does_not_stop_the_report(self):
        with patch("server._safe_ip", side_effect=AssertionError("no lookup expected")):
            self.assertEqual(server.try_fetch("https://[bad", "x")[1], 0)
        self.assertEqual(inspect(meta(og__video="https://[bad") + POSTER)["card"]["video"], "https://[bad")


class Thumbnails(unittest.TestCase):
    def test_whatsapp_and_bluesky_limits_are_facts_not_failures(self):
        with patch(f"{__name__}.IMAGE", IMAGE + b"\0" * 1_000_000):
            r = inspect(POSTER)
        for name in ("WhatsApp", "Bluesky"):
            self.assertEqual((row(r, name)["ok"], row(r, name)["group"]), (False, "platform"))
            self.assertNotIn(row(r, name)["label"], r["summary"]["checks_failed"])
        self.assertTrue(row(inspect(POSTER), "WhatsApp")["ok"])
