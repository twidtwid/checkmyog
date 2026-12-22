"""Check My OG: fetch a page as a link-preview crawler would, check its Open
Graph tags and its og:video and og:image files, and serve a page that previews
the cards.

GET /                    the checker page (public/index.html)
GET /api/inspect?url=…   JSON (or Markdown with &format=md): tags, checks, verdicts
GET /api/stats           {"checks": N}, successful checks so far
GET /healthz             liveness for the host

Standard library only, plus the ffprobe binary (from ffmpeg) for video facts.

Fetching arbitrary URLs from a public page is an SSRF risk, so every hop
(including redirects) resolves the host, refuses private/loopback/link-local/
reserved addresses, and connects to the checked IP itself (no second DNS
lookup to rebind). http/https only, ports 80/443, size caps, a per-client
rate limit.

Environment: PORT (default 8080), POSTHOG_KEY and POSTHOG_HOST (optional
analytics; unset means none), PUBLIC_URL (the base URL written into the page,
llms.txt and openapi.json; default https://checkmyog.com), CLIENT_IP_HEADER
(the proxy header that carries the client IP; default Fly-Client-IP),
COUNTER_PATH (file that keeps the checks total across restarts; unset = memory).

SIGTERM shuts down cleanly (exit 0).
"""
import hashlib
import html
import http.client
import io
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar
from urllib.parse import parse_qs, urljoin, urlsplit

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public")
PORT = int(os.environ.get("PORT", "8080"))
PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://checkmyog.com").rstrip("/")
# Only trust a client-IP header your proxy sets (Fly sets Fly-Client-IP); empty = socket address.
CLIENT_IP_HEADER = os.environ.get("CLIENT_IP_HEADER", "Fly-Client-IP")
POSTHOG_KEY = os.environ.get("POSTHOG_KEY", "")
POSTHOG_HOST = os.environ.get("POSTHOG_HOST", "https://us.i.posthog.com").rstrip("/")
# Where the "URLs checked" total is kept across restarts; empty = in memory only.
COUNTER_PATH = os.environ.get("COUNTER_PATH", "")
UA = {"x": "Twitterbot/1.0",
      "facebook": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"}
HTML_CAP = 2 * 1024 * 1024
VIDEO_CAP = 50 * 1024 * 1024        # Discord reads at most 50 MB
TIMEOUT = 12
ALLOWED_PORTS = (80, 443)
RATE = (20, 60)            # requests per window seconds, per client IP
_hits: dict[str, list[float]] = {}
_lock = threading.Lock()
# The page checks its own URL on every load. Under a crowd that would refetch our own
# page, video and poster for each visitor, so that one check is cached briefly.
SELF_CACHE_TTL = 600
_self_cache: dict = {}
# A check can hold a video of up to VIDEO_CAP in memory; cap how many run at once so a
# crowd queues instead of running the machine out of memory.
_slots = threading.BoundedSemaphore(int(os.environ.get("MAX_CONCURRENT_CHECKS", "6")))
_checks = 0


class Refused(Exception):
    pass


class Unusable(Refused):
    """A URL that leads nowhere (bad syntax, no such host), as opposed to one the guard blocks."""


class Busy(Exception):
    """Every check slot stayed taken for 30 s."""


def _safe_ip(host: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise Unusable(f"cannot resolve {host}")
    if not infos:
        raise Unusable(f"cannot resolve {host}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise Refused(f"{host} resolves to a non-public address")
    return infos[0][4][0]


def _page_url(url: str) -> str:
    # Accept a bare domain, but never reinterpret another scheme as an HTTPS host.
    if re.match(r"^[a-z][a-z0-9+.-]*://", url, re.IGNORECASE):
        return url
    return "https://" + url


def _target(url: str):
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError as exc:
        raise Unusable("invalid URL or port") from exc
    if u.scheme not in ("http", "https") or not u.hostname:
        raise Unusable("only http(s) URLs")
    if u.username is not None:
        raise Refused("URLs with credentials are not supported")
    if port is None:
        port = 443 if u.scheme == "https" else 80
    if port not in ALLOWED_PORTS:
        raise Refused("only ports 80 and 443")
    return u, port


def fetch(url: str, ua: str, method: str = "GET", rng: str | None = None,
          cap: int = HTML_CAP, hops: int = 5):
    """One request with redirects followed by hand. Returns
    (final_url, status, headers{lower: value}, body bytes, truncated)."""
    for _ in range(hops + 1):
        u, port = _target(url)
        ip = _safe_ip(u.hostname, port)
        conn = http.client.HTTPConnection(u.hostname, port, timeout=TIMEOUT)
        try:
            conn.sock = socket.create_connection((ip, port), timeout=TIMEOUT)
            if u.scheme == "https":
                conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=u.hostname)
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            headers = {"User-Agent": ua, "Accept": "*/*", "Accept-Encoding": "identity"}
            if rng:
                headers["Range"] = rng
            conn.request(method, path, headers=headers)
            r = conn.getresponse()
            hdrs = {k.lower(): v for k, v in r.getheaders()}
            if r.status in (301, 302, 303, 307, 308) and "location" in hdrs:
                try:
                    url = urljoin(url, hdrs["location"])
                except ValueError as exc:
                    raise Unusable("invalid redirect URL") from exc
                continue
            body = b"" if method == "HEAD" else r.read(cap + 1)
            return url, r.status, hdrs, body[:cap], len(body) > cap
        finally:
            conn.close()
    raise Unusable("too many redirects")


class Meta(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[tuple[str, str]] = []
        self.icons: list[tuple[str, str]] = []   # (rel, href): the icon Messages shows on a card without an image
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            # One tag may carry both, as in <meta name="twitter:title" property="og:title">.
            keys = [(a.get(k) or "").strip().lower() for k in ("property", "name")]
            if a.get("content") is not None:
                self.tags += [(k, a["content"].strip()) for k in dict.fromkeys(keys) if k]
        elif tag == "link":
            rel = (a.get("rel") or "").lower().split()
            if a.get("href") and ("icon" in rel or "apple-touch-icon" in rel):
                self.icons.append(("apple-touch-icon" if "apple-touch-icon" in rel else "icon", a["href"].strip()))
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def first(tags, *keys):
    for k in keys:
        for tk, v in tags:
            if tk == k and v:
                return v
    return None


def media_groups(tags, root: str) -> list[dict]:
    """og:image or og:video as ogp.me's arrays: each root tag starts an item and
    the structured properties after it belong to that item. og:video:url is the
    root under another name, so it only starts an item when the current one
    already has a URL of that kind. Properties written before any root go to the first item."""
    items: list[dict] = []
    for key, value in tags:
        if not value or not (key == root or key.startswith(root + ":")):
            continue
        prop = key[len(root) + 1:] or "root"
        if prop not in ("root", "url", "secure_url", "type", "width", "height", "alt"):
            continue
        cur = items[-1] if items else None
        started = cur and any(k in cur for k in ("root", "url", "secure_url"))
        if cur is None or (started and (prop == "root" or (prop in ("url", "secure_url") and prop in cur))):
            cur = {}
            items.append(cur)
        cur.setdefault(prop, value)
    seen: dict[str, dict] = {}      # a page that prints the same tags twice still has one image or video
    for i in items:
        if url := i.get("root") or i.get("url") or i.get("secure_url"):
            seen.setdefault(url, i)
    return list(seen.values())


def mp4_boxes(data: bytes) -> list[str]:
    """Top-level MP4 box names in file order (enough to see faststart)."""
    out, i = [], 0
    while i + 8 <= len(data) and len(out) < 20:
        size, name = struct.unpack(">I4s", data[i:i + 8])
        if size == 1 and i + 16 <= len(data):
            size = struct.unpack(">Q", data[i + 8:i + 16])[0]
        out.append(name.decode("latin-1"))
        if size < 8:
            break
        i += size
    return out


def image_size(data: bytes):
    """(format, width, height) from a PNG, JPEG, GIF or WebP header, else None."""
    def dimensions(fmt, width, height):
        return (fmt, width, height) if width and height else None

    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return dimensions("png", *struct.unpack(">II", data[16:24]))
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return dimensions("gif", *struct.unpack("<HH", data[6:10]))
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = int.from_bytes(data[24:27], "little") + 1
            h = int.from_bytes(data[27:30], "little") + 1
            return ("webp", w, h)
        if chunk == b"VP8 " and len(data) >= 30:
            w, h = struct.unpack("<HH", data[26:30])
            return dimensions("webp", w & 0x3FFF, h & 0x3FFF)
        if chunk == b"VP8L" and len(data) >= 25:
            b = data[21:25]
            w = 1 + (((b[1] & 0x3F) << 8) | b[0])
            h = 1 + (((b[3] & 0xF) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
            return ("webp", w, h)
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            seg = struct.unpack(">H", data[i + 2:i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return dimensions("jpeg", w, h)
            i += 2 + seg
    return None


def probe(data: bytes) -> dict:
    with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
        f.write(data)
        f.flush()
        try:
            res = subprocess.run(
                ["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
                 "-show_streams", f.name], capture_output=True, text=True, timeout=20, check=False)
            return json.loads(res.stdout or "{}")
        except Exception as e:      # noqa: BLE001 — report, never 500
            return {"error": str(e)}


# Label → (group, key). Groups order the report; keys let the page work out
# per-platform verdicts.
GROUPS = [
    ("Page answers 200", "page", "page_ok"), ("Facebook crawler", "page", "fb"),
    ("og:image present", "tags", "image"), ("twitter:card", "tags", "twcard"),
    ("og:video present", "tags", "video"), ("twitter:player:stream present", "tags", "video"),
    ("Video URL is absolute", "tags", "https"),
    ("og:video:type", "tags", "vtype"), ("og:video:width", "tags", "vdims"),
    ("og:video", "tags", ""), ("More than one", "tags", ""), ("twitter:player", "tags", ""),
    ("og:image URL", "tags", ""),
    ("Video answers 200", "video", "v200"), ("Served as video/mp4", "video", "vctype"),
    ("Range requests", "video", "range"), ("Faststart", "video", "faststart"),
    ("H.264", "video", "h264"), ("WebM codec", "video", "codec"), ("yuv420p", "video", "yuv"), ("Real size", "video", "vsize"),
    ("Duration", "video", "dur"), ("iMessage size", "platform", "imsize"), ("iMessage page", "platform", "impage"),
    ("Discord size", "platform", "dcsize"), ("Discord video format", "platform", "dcfmt"),
    ("WhatsApp", "platform", ""), ("Bluesky", "platform", ""),
    ("Fallback: poster answers", "poster", "poster_http"), ("Fallback", "poster", ""),
]


def check(ok, label, detail=""):
    group, key = next(((g, k) for pre, g, k in GROUPS if label.startswith(pre)), ("other", ""))
    return {"ok": bool(ok), "info": False, "label": label, "detail": detail, "group": group, "key": key}


def note(label, detail=""):
    """A row that is a fact, not a verdict: ok is null, info is true, and the
    passed/failed counts leave it out. A page without og:video gets one, since
    most pages have none and every app shows og:image anyway."""
    group, _ = next(((g, k) for pre, g, k in GROUPS if label.startswith(pre)), ("other", ""))
    return {"ok": None, "info": True, "label": label, "detail": detail, "group": group, "key": ""}


IMAGE_TAGS = ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src")
VIDEO_TAGS = ("og:video:secure_url", "og:video", "og:video:url", "twitter:player:stream")
DISCORD_VIDEO = ("video/mp4", "video/webm", "video/quicktime")
# What a video URL can lead to that is no video file, by content type.
NOT_A_FILE = {
    "text/html": "a player page, not a video file",
    "application/xhtml+xml": "a player page, not a video file",
    "application/x-shockwave-flash": "Flash, which browsers no longer run",
    "application/vnd.apple.mpegurl": "an HLS stream: Messages needs a tap to play it",
    "application/x-mpegurl": "an HLS stream: Messages needs a tap to play it",
}


def media_type(value) -> str:
    return (value or "").split(";")[0].strip().lower()


def try_fetch(url: str, ua: str, **kwargs):
    """fetch() for the files a page names. A dead host or a broken URL there is a finding
    about that page, so it comes back as status 0 instead of ending the check. An address
    the SSRF guard blocks still ends it."""
    try:
        return (*fetch(url, ua, **kwargs), "")
    except (Unusable, OSError, http.client.HTTPException) as e:
        return url, 0, {}, b"", False, f"could not fetch: {e or type(e).__name__}"


def inspect(url: str) -> dict:
    url = _page_url(url)
    final, status, _, body, page_trunc = fetch(url, UA["x"])
    p = Meta()
    p.feed(body.decode("utf-8", "replace"))
    tags = p.tags

    def absu(value):
        try:
            return urljoin(final, value) if value else None
        except ValueError:          # malformed: keep it, so the report shows it and fetch refuses it
            return value

    images, videos = media_groups(tags, "og:image"), media_groups(tags, "og:video")
    # ogp.me: when a tag repeats, the first one wins.
    img, vid = (images or [{}])[0], (videos or [{}])[0]
    image_raw = img.get("root") or img.get("url") or img.get("secure_url") or first(tags, "twitter:image", "twitter:image:src")
    video_raw, video_source = vid.get("secure_url") or vid.get("root") or vid.get("url"), "og:video"
    if not video_raw:
        # Messages and Discord both document this tag as another way to name the file.
        video_raw = first(tags, "twitter:player:stream")
        video_source = "twitter:player:stream" if video_raw else None
        vid = {"type": first(tags, "twitter:player:stream:content_type"),
               "width": first(tags, "twitter:player:width"), "height": first(tags, "twitter:player:height")} if video_raw else {}

    card = {
        "title": first(tags, "og:title", "twitter:title") or p.title.strip(),
        "description": first(tags, "og:description", "twitter:description", "description"),
        "image": absu(image_raw),
        "image_alt": img.get("alt") or first(tags, "twitter:image:alt"),
        "image_count": len(images),
        "video": absu(video_raw),
        "video_source": video_source,
        "video_count": len(videos),
        "video_type": vid.get("type"),
        "video_w": vid.get("width"),
        "video_h": vid.get("height"),
        "video_alt": vid.get("alt"),
        "twitter_player": absu(first(tags, "twitter:player")),
        "twitter_card": first(tags, "twitter:card"),
        "site": first(tags, "og:site_name"),
        "og_type": first(tags, "og:type"),
        "domain": urlsplit(final).hostname,
        # Messages puts the site icon on a card that has no image (apple-touch-icon first).
        "icon": absu(next((h for r, h in p.icons if r == "apple-touch-icon"), None) or next((h for _, h in p.icons), None)),
        # Discord and X build nothing from a page with neither og: nor twitter: tags; the others fall back to <title>.
        "og_tags": sum(1 for k, _ in tags if k.startswith(("og:", "twitter:"))),
    }
    checks = [check(status == 200, "Page answers 200 to Twitterbot", f"HTTP {status}, {final}"),
              check(not page_trunc and len(body) <= 1024 * 1024, "iMessage page size guideline (HTML ≤ 1 MB)",
                    f"{len(body) / 1024:,.0f} KB" + (" or more" if page_trunc else ""))]
    # Does Facebook's crawler get the same page? Judged on the tag that matters most for this page.
    _, fb_status, _, fb_body, _, fb_err = try_fetch(url, UA["facebook"])
    if card["video"] or card["image"]:
        fbp = Meta()
        fbp.feed(fb_body.decode("utf-8", "replace"))
        kind, keys = ("video", VIDEO_TAGS) if card["video"] else ("image", IMAGE_TAGS)
        checks.append(check(fb_status == 200 and bool(first(fbp.tags, *keys)),
                            f"Facebook crawler sees og:{kind} too", fb_err or f"HTTP {fb_status}"))
    else:
        checks.append(check(fb_status == 200, "Facebook crawler gets the page too", fb_err or f"HTTP {fb_status}"))
    checks.append(check(bool(card["image"]), "og:image present (the poster)", card["image"] or "missing"))
    if image_raw:
        absolute = re.match(r"https?://", image_raw, re.IGNORECASE)
        checks.append(check(absolute, "og:image URL is absolute", absolute.group().lower() if absolute else image_raw))
    if len(images) > 1:
        checks.append(note("More than one og:image", f"{len(images)} given; the first is checked here. "
                                                     "Discord can show up to 4 as a gallery"))
    checks.append(check(card["twitter_card"] in ("summary_large_image", "player"), "twitter:card is summary_large_image",
                        card["twitter_card"] or "missing"))
    if card["video"]:
        checks.append(check(True, f"{video_source} present", card["video"]))
    else:
        # Not a failure: most pages have no video, and only iMessage and Discord ever play one.
        checks.append(note("og:video (optional)", "none, like most pages. Only iMessage and Discord ever play one; "
                                                  "every other app shows og:image anyway"))
    # X's Player Card is an iframe page (twitter:player), separate from any video file. Its docs
    # require these tags once twitter:card is player; without that value X ignores them.
    if card["twitter_card"] == "player":
        player = first(tags, "twitter:player")
        checks.append(check((player or "").lower().startswith("https://"), "twitter:player is an https player page",
                            player or "missing; X requires it with twitter:card=player"))
        pw, ph = first(tags, "twitter:player:width"), first(tags, "twitter:player:height")
        checks.append(check((pw or "").isdigit() and (ph or "").isdigit(), "twitter:player:width/height given in pixels",
                            f"{pw}×{ph}" if pw or ph else "missing"))
    elif card["twitter_player"]:
        checks.append(note("twitter:player (unused)", f"{card['twitter_player']}; X reads it only with twitter:card=player"))
    video, size, over, isfile, trunc = {}, 0, "", False, False
    if card["video"]:
        declared = media_type(card["video_type"])
        type_tag, dims_tag = (("og:video:type", "og:video:width/height") if video_source == "og:video"
                              else ("twitter:player:stream:content_type", "twitter:player:width/height"))
        if len(videos) > 1:
            later = [absu(g.get("secure_url") or g.get("root") or g.get("url")) for g in videos[1:]]
            checks.append(note("More than one og:video", f"{len(videos)} given; the first wins and is checked here. "
                                                         f"Also: {', '.join(later[:3])}"))
        checks.append(check(video_raw.lower().startswith("https://"), "Video URL is absolute https", video_raw))
        checks.append(check(declared == "video/mp4", "og:video:type is video/mp4" if video_source == "og:video"
                            else f"{type_tag} is video/mp4",
                            (f"{card['video_type']}: {NOT_A_FILE[declared]}" if declared in NOT_A_FILE else card["video_type"])
                            or "missing"))
        checks.append(check(bool(card["video_w"] and card["video_h"]), f"{dims_tag} given",
                            f"{card['video_w']}×{card['video_h']}" if card["video_w"] or card["video_h"] else "missing"))
        if video_source == "og:video":
            checks.append(check(True, "og:video:alt given", card["video_alt"]) if card["video_alt"]
                          else note("og:video:alt (optional)", "missing; it describes the video in words"))
        _, vs, vh, vbody, trunc, verr = try_fetch(card["video"], UA["x"], cap=VIDEO_CAP)
        ctype = vh.get("content-type", "")
        served = media_type(ctype)
        isfile = vs == 200 and served not in NOT_A_FILE
        checks.append(check(vs == 200, "Video answers 200 to Twitterbot", verr or f"HTTP {vs}"))
        if vs == 200:
            checks.append(check(served == "video/mp4", "Served as video/mp4",
                                f"{ctype}: {NOT_A_FILE[served]}" if served in NOT_A_FILE else ctype or "no content-type"))
            fmt_ok = served in DISCORD_VIDEO and (not declared or declared in DISCORD_VIDEO)
            checks.append(check(fmt_ok, "Discord video format (MP4, WebM or MOV)",
                                f"served as {served or 'nothing'}, tag says {declared or 'nothing'}"))
    if isfile:      # a player page or a dead link has no codec, size or range support to report
        _, rs, rh, _, _, rerr = try_fetch(card["video"], UA["x"], rng="bytes=0-1023", cap=2048)
        checks.append(check(rs == 206, "Range requests work (206)", rerr or f"HTTP {rs}, {rh.get('content-range', '')}"))
        size = len(vbody)
        over = f" (over the {VIDEO_CAP // 1024 // 1024} MB read cap)" if trunc else ""
        checks.append(check(not trunc, "Discord size limit (video ≤ 50 MB)", f"{size / 1024:,.0f} KB{over}"))
        webm = served == "video/webm"
        if not webm:
            boxes = mp4_boxes(vbody[:1024 * 1024] if not trunc else vbody)
            fast = "moov" in boxes and "mdat" in boxes and boxes.index("moov") < boxes.index("mdat")
            checks.append(check(fast, "Faststart (moov before mdat)", " → ".join(boxes[:6])))
        if not trunc:
            pr = probe(vbody)
            v = next((s for s in pr.get("streams", []) if s.get("codec_type") == "video"), {})
            a = next((s for s in pr.get("streams", []) if s.get("codec_type") == "audio"), None)
            dur = float(pr.get("format", {}).get("duration") or 0)
            video = {"codec": v.get("codec_name"), "profile": v.get("profile"), "pix_fmt": v.get("pix_fmt"),
                     "width": v.get("width"), "height": v.get("height"), "fps": v.get("r_frame_rate"),
                     "duration": round(dur, 2), "audio": bool(a), "bytes": size}
            codec = f"{v.get('codec_name')} {v.get('profile') or ''}".strip()
            if webm:
                checks.append(check(v.get("codec_name") in ("vp8", "vp9", "av1"), "WebM codec is VP8, VP9 or AV1", codec))
            else:
                checks.append(check(v.get("codec_name") == "h264", "H.264 video", codec))
            checks.append(check(v.get("pix_fmt") == "yuv420p", "yuv420p (plays everywhere)", v.get("pix_fmt") or "?"))
            if card["video_w"] and card["video_h"]:
                match = str(v.get("width")) == card["video_w"] and str(v.get("height")) == card["video_h"]
                checks.append(check(match, "Real size matches the tags",
                                    f"file {v.get('width')}×{v.get('height')}, tags {card['video_w']}×{card['video_h']}"))
            checks.append(check(0 < dur <= 140, "Duration under 2:20", f"{dur:.1f} s"))
    poster = {}
    if card["image"]:
        _, ist, ih, ibody, _, ierr = try_fetch(card["image"], UA["x"], cap=6 * 1024 * 1024)
        ctype = ih.get("content-type", "")
        checks.append(check(ist == 200 and ctype.startswith("image/"),
                            "Fallback: poster answers 200 as an image",
                            ierr or f"HTTP {ist}, {ctype}, {len(ibody) / 1024:,.0f} KB"))
        dims = image_size(ibody)
        if dims:
            fmt, iw, ih_ = dims
            poster = {"format": fmt, "width": iw, "height": ih_, "bytes": len(ibody)}
            checks.append(check(fmt in ("png", "jpeg", "gif", "webp"),
                                "Fallback: poster is PNG, JPEG, GIF or WebP", fmt))
            checks.append(check(iw >= 600 and abs(iw / ih_ - 1.91) < 0.05,
                                "Fallback: poster is a large card (≥ 600 px wide, 1.91:1)",
                                f"{iw}×{ih_} ({iw / ih_:.2f}:1)" + ("" if iw >= 900 else "; Apple suggests 900 or more for Messages")))
            tw, th = img.get("width"), img.get("height")
            if tw and th:
                checks.append(check(str(iw) == tw and str(ih_) == th,
                                    "Fallback: poster size matches og:image:width/height",
                                    f"file {iw}×{ih_}, tags {tw}×{th}"))
            if video.get("width"):
                same = abs(iw / ih_ - video["width"] / video["height"]) < 0.02
                checks.append(check(same, "Fallback: poster and video have the same shape",
                                    f"poster {iw / ih_:.2f}:1, video {video['width'] / video['height']:.2f}:1"))
            checks.append(check(len(ibody) <= 5 * 1024 * 1024, "Fallback: poster ≤ 5 MB",
                                f"{len(ibody) / 1024:,.0f} KB"))
            checks.append(check(len(ibody) < 600 * 1024 and iw >= 300 and iw / ih_ <= 4,
                                "WhatsApp thumbnail guideline (under 600 KB, ≥ 300 px wide, up to 4:1)",
                                f"{len(ibody) / 1024:,.0f} KB, {iw}×{ih_}"))
            checks.append(check(len(ibody) <= 1_000_000, "Bluesky thumbnail limit (≤ 1,000,000 bytes)",
                                f"{len(ibody):,} bytes; a posting app may shrink a larger image first"))
        else:
            checks.append(check(False, "Fallback: poster size readable", "unknown image format"))
        alt = card["image_alt"]
        checks.append(check(bool(alt), "Fallback: poster has alt text", alt or "missing"))
    if isfile:
        # Apple's 10 MB covers the icon, image and video together; the icon is small, so video + poster.
        still = poster.get("bytes", 0)
        checks.append(check(not trunc and size + still <= 10 * 1024 * 1024,
                            "iMessage size guideline (video + poster ≤ 10 MB)",
                            f"video {size / 1024:,.0f} KB{over} + poster {still / 1024:,.0f} KB; "
                            "Apple's 10 MB covers icon, image and video together"))
    order = ["page", "tags", "video", "platform", "poster", "other"]
    checks.sort(key=lambda x: order.index(x["group"]))      # stable: keeps order within a group
    result = {"url": url, "final_url": final, "card": card, "checks": checks, "video": video,
              "poster": poster,
              "tags": [t for t in tags if t[0].startswith(("og:", "twitter:"))]}
    result.update(verdicts(result))
    return result


def load_checks() -> None:
    global _checks
    try:
        with open(COUNTER_PATH, encoding="utf-8") as f:
            _checks = int(f.read().strip() or 0)
    except (OSError, ValueError):
        _checks = 0


def count_check() -> int:
    """Add one successful check to the total and return it. The file is
    replaced atomically, so a crash mid-write never leaves it half written."""
    global _checks
    with _lock:
        _checks += 1
        if COUNTER_PATH:
            try:
                with open(COUNTER_PATH + ".tmp", "w", encoding="utf-8") as f:
                    f.write(str(_checks))
                os.replace(COUNTER_PATH + ".tmp", COUNTER_PATH)
            except OSError:
                pass
        return _checks


def track(event: str, client: str, ua: str, props: dict) -> None:
    """Send one server-side event to PostHog, in the background, never raising.
    Covers API callers that never run the page's JavaScript. The distinct_id is
    a daily hash of IP and user agent: counts visitors without storing either."""
    if not POSTHOG_KEY:
        return
    day = time.strftime("%Y-%m-%d", time.gmtime())
    who = hashlib.sha256(f"{day}|{client}|{ua}".encode()).hexdigest()[:24]
    body = json.dumps({"api_key": POSTHOG_KEY, "event": event, "distinct_id": who,
                       "properties": {**props, "$ip": client, "$raw_user_agent": ua,
                                      "$process_person_profile": False, "$lib": "checkmyog-server"}}).encode()

    def send():
        try:
            req = urllib.request.Request(f"{POSTHOG_HOST}/i/v0/e/", data=body,
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).close()
        except Exception:      # noqa: BLE001 — analytics must never break a check
            return
    threading.Thread(target=send, daemon=True).start()


def build_id() -> str:
    """Short hash of the page and its support list. The page compares it with the
    one the API sends and reloads itself once when they differ, so a tab left open
    across a deploy stops judging new data by yesterday's rules."""
    h = hashlib.sha256()
    for name in ("index.html", "support.json"):
        try:
            with open(os.path.join(ROOT, name), "rb") as f:
                h.update(f.read())
        except OSError:
            pass
    return h.hexdigest()[:12]


BUILD = build_id()

# The checker plus one guide page per app or tag: path, tab label, file in public/.
GUIDES = [("/", "Checker", None),
          ("/og-video", "og:video", "og-video.html"),
          ("/imessage", "iMessage", "imessage.html"),
          ("/discord", "Discord", "discord.html"),
          ("/slack", "Slack", "slack.html"),
          ("/linkedin", "LinkedIn", "linkedin.html")]
# /imessage.html and /imessage/ go to /imessage, so the raw template is never served
# and each guide has one address.
GUIDE_ALIASES = {alias: path for path, _, name in GUIDES if name for alias in ("/" + name, path + "/")}


def tabs_html(path: str) -> str:
    """The tab row under the top bar. Plain links, so crawlers follow them."""
    path = "/" if path == "/index.html" else path
    links = "".join(f'<a href="{p}"' + (' aria-current="page"' if p == path else "") + f">{label}</a>"
                    for p, label, _ in GUIDES)
    return f'<nav class="tabs" aria-label="Pages"><div class="tabs-in">{links}</div></nav>'


def load_support() -> dict:
    try:
        with open(os.path.join(ROOT, "support.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"as_of": "?", "platforms": [], "untested": []}


RES_TEXT = {"plays": "PLAYS", "poster": "POSTER"}
RES_TIP = {"plays": "Plays the og:video", "poster": "Shows og:image"}


def support_html() -> dict:
    """The platform table and the refresh list as HTML, filled into the page on
    the server so crawlers that run no JavaScript still read them. The page's
    own script redraws both once a check comes back."""
    sup, e = load_support(), html.escape
    order = {"plays": 0, "poster": 1}
    rows = []
    for p in sorted(sup.get("platforms", []), key=lambda p: order.get(p["status"], 2)):
        res = p["status"] if p["status"] in RES_TEXT else "unknown"
        src = (f'<a href="{e(p["source"])}" target="_blank" rel="noopener">source</a>' if p.get("source") else "")
        rows.append(f'<tr><td>{e(p["platform"])}</td><td class="res {res}" title="{e(RES_TIP.get(res, "Not documented"))}">'
                    f'{RES_TEXT.get(res, "MAYBE")}</td><td class="note">{e(p.get("note", ""))}</td><td class="src">{src}</td></tr>')
    items = [f'<li><b>{e(p["platform"])}: </b>{e(p["refresh"])} '
             f'<a href="{e(p["refresh_source"])}" target="_blank" rel="noopener">source</a></li>'
             for p in sup.get("platforms", []) if p.get("refresh")]
    items.append("<li><b>Everyone else: </b>no documented way to refresh; a new URL is the fix.</li>")
    untested = sup.get("untested", [])
    return {
        "PLATFORM_ROWS": "".join(rows),
        "UNTESTED": e(f"No evidence either way: {', '.join(untested)}.") if untested else "",
        "SUPPORT_AS_OF": e(f"Support as of {sup.get('as_of')}"),
        "REFRESH_TIP": e((sup.get("refresh") or {}).get("tip", "")),
        "REFRESH_ITEMS": "".join(items),
    }


def verdicts(r: dict) -> dict:
    """Shared API and browser predictions for the checked media."""
    c, ok = r["card"], {x["key"]: x["ok"] for x in r["checks"] if x["key"]}
    # Advice that no app documents as a condition for playing (size tags, length) doesn't block a
    # verdict: Discord measures the file itself, and neither app publishes a maximum length.
    video_ok = (c["video"] or "").lower().startswith("https://") and all(
        x["ok"] for x in r["checks"] if x["group"] == "video" and x["key"] not in ("vsize", "dur", "vctype"))
    mp4 = ok.get("vctype", True) and media_type(c.get("video_type")) in ("", "video/mp4")
    poster = "poster" if c["image"] else "none"
    rule = {
        "iMessage": mp4 and ok.get("imsize") and ok.get("impage", True),
        "Discord": ok.get("dcfmt", True) and bool(c["image"]) and ok.get("poster_http", True) and ok.get("dcsize", True),
    }
    sup = load_support()
    platforms = []
    for p in sup.get("platforms", []):
        name = p["platform"]
        if p["status"] == "plays":
            res = "plays" if video_ok and rule.get(name, True) else poster
        else:
            res = poster
        platforms.append({"platform": name, "result": res, "note": p.get("note", ""),
                          "source": p.get("source", ""), "refresh": p.get("refresh"),
                          "refresh_source": p.get("refresh_source")})
    scored = [x for x in r["checks"] if x["group"] != "platform" and not x.get("info")]
    return {
        "summary": {
            "video_plays_in": [p["platform"] for p in platforms if p["result"] == "plays"],
            "everywhere_else": poster,
            "checks_passed": sum(1 for x in scored if x["ok"]),
            "checks_failed": [x["label"] for x in scored if not x["ok"]],
        },
        "platforms": platforms,
        "support_as_of": sup.get("as_of"),
        "refresh_tip": (sup.get("refresh") or {}).get("tip"),
        "untested_platforms": sup.get("untested", []),
    }


def to_markdown(r: dict) -> str:
    def cell(t):
        return str(t).replace("|", "\\|").replace("\n", " ")

    c, sm, v, p = r["card"], r["summary"], r.get("video") or {}, r.get("poster") or {}
    out = [f"# Check My OG: {r['final_url']}", ""]
    out.append(f"- Video plays in: {', '.join(sm['video_plays_in']) or 'none'}")
    if sm["everywhere_else"] == "poster":
        out.append("- Everywhere else: og:image poster")
    elif c.get("og_tags"):
        out.append("- Everywhere else: no og:image, so no picture: iMessage and Facebook make a text-only card; "
                   "Discord a text embed; X a small card")
    else:
        out.append("- Everywhere else: no og tags at all: Discord and X show just the link; iMessage and Facebook make a "
                   "text-only card from the page title; Slack falls back to the meta description and shows nothing "
                   "without one; LinkedIn and WhatsApp document nothing for this case")
    notes = sum(1 for x in r["checks"] if x.get("info"))
    out.append(f"- Checks: {sm['checks_passed']} passed, {len(sm['checks_failed'])} failed"
               + (f", {notes} note{'s' if notes > 1 else ''}" if notes else ""))
    out += ["", "## Files", ""]
    if c.get("video"):
        out.append(f"- {c.get('video_source') or 'og:video'}: {c['video']}")
        if v.get("codec"):
            out.append(f"  - {v['codec']} {v.get('profile') or ''}, {v['pix_fmt']}, {v['width']}x{v['height']}, "
                       f"{v['fps']} fps, {v['duration']} s, {'audio' if v['audio'] else 'no audio'}, {v['bytes']} bytes")
    else:
        out.append("- og:video: none (optional)")
    out.append(f"- og:image: {c.get('image') or 'missing'}")
    if p.get("width"):
        out.append(f"  - {p['format']}, {p['width']}x{p['height']}, {p['bytes']} bytes")
    out += ["", "## Checks", "", "| Result | Group | Check | Value |", "|---|---|---|---|"]
    for x in r["checks"]:
        if x.get("info"):
            res = "NOTE"
        else:
            res = ("YES" if x["ok"] else "NO") if x["group"] == "platform" else ("PASS" if x["ok"] else "FAIL")
        label = x["label"]
        if label.startswith("Fallback: "):        # the group column says it; start the sentence instead
            label = label[len("Fallback: "):]
            label = label[:1].upper() + label[1:]
        out.append(f"| {res} | {x['group']} | {cell(label)} | {cell(x['detail'])} |")
    out += ["", f"## Platforms (support as of {r.get('support_as_of')})", "", "| App | This URL | Note |", "|---|---|---|"]
    for pl in r["platforms"]:
        out.append(f"| {pl['platform']} | {pl['result']} | {pl['note']} |")
    if r.get("untested_platforms"):
        out += ["", f"No evidence either way: {', '.join(r['untested_platforms'])}."]
    if r.get("refresh_tip"):
        out += ["", "## Stuck on an old preview?", "", r["refresh_tip"], ""]
        out += [f"- {pl['platform']}: {pl['refresh']} ({pl['refresh_source']})" for pl in r["platforms"] if pl.get("refresh")]
        out.append("- Everyone else: no documented way to refresh; a new URL is the fix.")
    out += ["", "## Tags", ""] + [f"- `{k}`: {val}" for k, val in r["tags"]]
    return "\n".join(out) + "\n"


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    extensions_map: ClassVar[dict] = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8",
        ".json": "application/json", ".mp4": "video/mp4",
    }

    def send_head(self):
        """Static files, plus the single byte range SimpleHTTPRequestHandler
        ignores. The site's own og:video has to pass the Range check it runs."""
        path = self.translate_path(self.path)
        self._static = os.path.isfile(path)
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
        if not (self._static and m and any(m.groups())):
            return super().send_head()
        size, (a, b) = os.path.getsize(path), m.groups()
        start, end = (int(a), min(int(b or size - 1), size - 1)) if a else (max(size - int(b), 0), size - 1)
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        with open(path, "rb") as f:
            f.seek(start)
            body = f.read(end - start + 1)
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        return io.BytesIO(body)

    # Files served with {{PUBLIC_URL}}, {{POSTHOG_KEY}}, {{POSTHOG_HOST}} and {{HOST_URL}} filled in.
    TEMPLATES: ClassVar[dict] = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/index.html": ("index.html", "text/html; charset=utf-8"),
        "/llms.txt": ("llms.txt", "text/plain; charset=utf-8"),
        "/openapi.json": ("openapi.json", "application/json"),
    }
    TEMPLATES.update({path: (name, "text/html; charset=utf-8") for path, _, name in GUIDES if name})
    # Other hostnames this app answers for, each with its own front page: the
    # 77-character test domain serves a page whose og set is correct, so whatever an
    # app does with that link, it is the length of the domain and nothing else.
    HOST_PAGES: ClassVar[dict] = {
        "thisisaridiculouslylongdomainnamemadeonlytotestyourlinkpreviews.international": "long.html",
    }

    def _template(self, name, ctype):
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            text = f.read()
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        host_url = ("https://" + host) if host in self.HOST_PAGES else PUBLIC_URL
        fills = {"PUBLIC_URL": PUBLIC_URL, "POSTHOG_KEY": POSTHOG_KEY, "POSTHOG_HOST": POSTHOG_HOST,
                 "HOST_URL": host_url, "BUILD": BUILD, "TABS": tabs_html(urlsplit(self.path).path)}
        if "{{PLATFORM_ROWS}}" in text:
            fills.update(support_html())
        for k, v in fills.items():
            text = text.replace("{{" + k + "}}", v)
        self._text(200, text, ctype)

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        if getattr(self, "_static", False):
            self.send_header("Accept-Ranges", "bytes")
        # Agents and other sites may call the API and read llms.txt from a browser.
        self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def _text(self, code, text, ctype="text/markdown; charset=utf-8"):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        """GET's routing, status and headers without the body. The inherited
        do_HEAD only knows static files: it 404'd /healthz and the API, and
        answered / with the length of the unfilled template."""
        self.do_GET()

    # Fly's own https redirect (force_https) is off in fly.toml: the long test domain reaches
    # this app over plain http from Cloudflare's proxy, because Fly cannot hold a certificate
    # for a hostname over 63 characters. So the app sends http to https itself for every other
    # host, judging by the scheme Fly saw at its edge (absent in tests and health checks).
    def _https_redirect(self):
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        proto = (self.headers.get("Fly-Forwarded-Proto") or self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto != "http" or not host or host in self.HOST_PAGES:
            return False
        self.send_response(301)
        self.send_header("Location", "https://" + host + self.path)
        self.send_header("Content-Length", "0")
        self.end_headers()
        return True

    def do_GET(self):
        if self._https_redirect():
            return
        u = urlsplit(self.path)
        if u.path == "/healthz":
            return self._text(200, "ok\n", "text/plain; charset=utf-8")
        if u.path in ("/api", "/api/"):
            return self._template("llms.txt", "text/markdown; charset=utf-8")
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        if u.path in ("/", "/index.html") and host in self.HOST_PAGES:
            return self._template(self.HOST_PAGES[host], "text/html; charset=utf-8")
        if u.path in GUIDE_ALIASES:
            self.send_response(301)
            self.send_header("Location", GUIDE_ALIASES[u.path] + (f"?{u.query}" if u.query else ""))
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if u.path in self.TEMPLATES:
            return self._template(*self.TEMPLATES[u.path])
        if u.path == "/api/stats":
            return self._json(200, {"checks": _checks, "build": BUILD})
        if u.path not in ("/api/inspect", "/api/check"):
            return super().do_HEAD() if self.command == "HEAD" else super().do_GET()
        client = (CLIENT_IP_HEADER and self.headers.get(CLIENT_IP_HEADER)) or self.client_address[0]
        now = time.time()
        with _lock:
            hits = [t for t in _hits.get(client, []) if now - t < RATE[1]]
            if len(hits) >= RATE[0]:
                return self._json(429, {"error": "Too many checks; wait a minute."})
            _hits[client] = hits + [now]
            if len(_hits) > 10_000:      # forget idle clients so the dict can't grow forever
                for k in [k for k, v in _hits.items() if now - v[-1] >= RATE[1]]:
                    del _hits[k]
        qs = parse_qs(u.query)
        url = (qs.get("url") or [""])[0].strip()
        md = (qs.get("format") or [""])[0] in ("md", "markdown", "text") or \
            "text/markdown" in (self.headers.get("Accept") or "")
        if not url:
            return self._json(400, {"error": "Give a URL: /api/inspect?url=https://example.com/"})
        ua = self.headers.get("User-Agent") or ""
        try:
            target, _ = _target(_page_url(url))
        except Refused as exc:
            return self._json(400, {"error": str(exc)})
        props = {"url": url, "domain": target.hostname,
                 "format": "md" if md else "json",
                 "via": "web" if self.headers.get("X-Checkmyog-Client") == "web" else "api",
                 "trigger": self.headers.get("X-Checkmyog-Trigger") or "api"}
        t0 = time.monotonic()
        default = self.headers.get("X-Checkmyog-Trigger") == "default"
        try:
            r = None
            if default:
                with _lock:
                    hit = _self_cache.get(url)
                if hit and now - hit[0] < SELF_CACHE_TTL:
                    r = dict(hit[1])
                    props["cached"] = True
            if r is None:
                if not _slots.acquire(timeout=30):
                    raise Busy()
                try:
                    r = inspect(url)
                finally:
                    _slots.release()
                if default:
                    with _lock:
                        if len(_self_cache) > 20:
                            _self_cache.clear()
                        _self_cache[url] = (now, dict(r))
            # The page checks its own URL on load; only checks someone asked for count.
            r["total_checks"] = _checks if default else count_check()
            r["build"] = BUILD
            self._text(200, to_markdown(r)) if md else self._json(200, r)
            sm = r["summary"]
            props.update(status=200, final_url=r["final_url"], video_plays_in=sm["video_plays_in"],
                         checks_passed=sm["checks_passed"], checks_failed=len(sm["checks_failed"]),
                         has_video=bool(r["card"]["video"]), has_image=bool(r["card"]["image"]))
        except Busy:
            self._json(503, {"error": "Busy right now; try again in a few seconds."})
            props.update(status=503, error="busy")
        except Refused as e:
            self._json(400, {"error": str(e)})
            props.update(status=400, error=str(e))
        except Exception as e:      # noqa: BLE001
            self._json(502, {"error": f"Fetch failed: {type(e).__name__}: {e}"})
            props.update(status=502, error=type(e).__name__)
        props["duration_ms"] = round((time.monotonic() - t0) * 1000)
        track("check_served", client, ua, props)


if __name__ == "__main__":
    load_checks()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    print(f"Serving :{PORT} from {ROOT}", flush=True)
    server.serve_forever()
    server.server_close()
    print("Stopped cleanly", flush=True)
