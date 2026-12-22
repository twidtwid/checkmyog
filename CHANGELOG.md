# Changelog

## v1.0.0 (unreleased)

The first versioned release brings together the hosted preview checker, its HTTP API and the self-hosted server.

### Included

- Interactive link previews, browser playback checks and a platform support table with sources.
- JSON and Markdown reports for page metadata, poster dimensions, video encoding, range requests and MP4 faststart.
- A standard-library Python server, a Docker image recipe with FFmpeg, optional analytics and an optional persistent counter.

### Changes since the unversioned site

- The browser uses the API's playback predictions. Discord requires a reachable poster, and Messages accounts for both page and media size.
- X previews prefer the Twitter-specific title. LinkedIn refresh guidance now distinguishes new shares from existing posts.
- The parser recognizes image URL aliases and checks real video tags in the Facebook crawler response. Incomplete or zero-size image headers produce an unreadable-poster check.
- Invalid ports, malformed hosts and URLs with credentials return a JSON 400 response. The fetcher closes connections on errors.
- Repeated `og:image` and `og:video` tags are read as ogp.me arrays: the first item wins and keeps its own type, size and alt text.
- `twitter:player:stream` counts as the video on a page without `og:video`. `twitter:card=player` pages are checked for the tags X requires.
- Discord verdicts accept WebM and MOV. Player pages, Flash and HLS streams are named as such instead of failing every file check.
- Missing or mismatched size tags and a length over 2:20 no longer turn a playable video into "plays nowhere".
- A relative `og:video` URL now fails the absolute https check. A dead media host is reported as a failed check instead of ending the inspection.
- New rows cover WhatsApp and Bluesky thumbnail limits, `og:video:alt` and absolute `og:image` URLs.
- Offline regression tests cover request policy, redirects, metadata, media parsing, API errors and client rate limits. GitHub Actions runs tests on Python 3.13 and 3.14 and checks Python with Ruff.

See the [platform audit](README.md#what-the-platforms-look-for) for evidence and limitations. Threads playback remains unverified.
