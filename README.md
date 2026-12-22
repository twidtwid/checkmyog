# Check My OG

[Check a link](https://checkmyog.com/) · [API reference](https://checkmyog.com/openapi.json) · [Platform data](public/support.json) · [Changelog](CHANGELOG.md)

See what people will see when they share your page. Check My OG reads the HTML that crawlers receive, downloads the poster and video, and shows which checks failed. It also draws approximate cards for Messages, Discord, X and other apps.

[![Check My OG showing a video preview and its fallback image](assets/social-preview.png)](https://checkmyog.com/)

## Check a URL

[Try the checker on its own page](https://checkmyog.com/?url=https%3A%2F%2Fcheckmyog.com%2F) for a working MP4 and poster. Try the [77-character domain](https://thisisaridiculouslylongdomainnamemadeonlytotestyourlinkpreviews.international/) to see how clients shorten a long name.

The hosted API allows 20 checks per minute per client IP. It needs no account or key. **Use public URLs only.** The hosted service records submitted URLs, including query strings. Keep signed links and tokens out of requests.

```sh
# JSON report. Encode the entire target so its query parameters stay together.
curl -fsSG https://checkmyog.com/api/inspect \
  --data-urlencode 'url=https://example.com/?edition=1&lang=en'

# Markdown report for an issue or a review
curl -fsSG https://checkmyog.com/api/inspect \
  --data-urlencode 'url=https://checkmyog.com/' --data 'format=md'
```

### Read the report

An HTTP 200 means the inspection finished. Check `summary.checks_failed` for problems with the page itself. For example, this command exits unsuccessfully if the report contains a failed check.

```sh
curl -fsSG https://checkmyog.com/api/inspect --data-urlencode 'url=https://checkmyog.com/' |
  jq -e '.summary.checks_failed == []'
```

- `checks[]` gives the result and supporting evidence for each check. Platform limits and notes sit outside the score. Missing `og:video` is a note.
- `card` holds resolved URLs and text. Compare it with `tags` and `final_url` if a redirect or a relative path changed the result.
- `poster` and `video` describe the downloaded files. An image URL alone does not guarantee a usable poster. Check the response and dimensions too.
- `summary.video_plays_in` lists predicted players. Each `platforms[]` entry includes a result (`plays`, `poster` or `none`), a source and any refresh advice. `none` can mean a text card or a bare link.

| GET route | Response |
| --- | --- |
| `/?url=…` | Interactive preview |
| `/api/inspect?url=…` | JSON by default. Use `format=md` or `Accept: text/markdown` for Markdown. `/api/check` is an alias. |
| `/api/stats` | Successful user checks and the page build ID |
| `/healthz` | Plain text `ok` for liveness checks |
| [`/support.json`](public/support.json) | Platform notes, evidence dates and untested apps |
| [`/openapi.json`](public/openapi.json) and [`/llms.txt`](public/llms.txt) | Machine-readable API description and usage guide |

Inspection errors return JSON with an `error` string even when you request Markdown. Fix the URL on **400**, wait for the rate window on **429**, check the upstream response on **502**, and retry later on **503**.

## What the platforms look for

Start with the [Open Graph properties](https://ogp.me/) in the original HTML. Include a description, an absolute image URL and useful alt text. A 1200 × 630 poster is a practical shared target. The checker's general threshold of 600 px wide near 1.91:1 can still fall short on LinkedIn.

| Platform | What to check | Evidence |
| --- | --- | --- |
| X (Twitter) | Use `twitter:card=summary_large_image` for the wide layout. Leave space along the bottom for the title strip. The domain sits below the image. | [Project observations](public/support.json) from 24 Oct 2026, including a 390 px viewport |
| iMessage | Use a downloadable video. Apple lists 1 MB for the page, 10 MB for all related assets and at least 900 px for image width. Playback depends on device settings. | [Apple TN3156](https://developer.apple.com/documentation/technotes/tn3156-create-rich-previews-for-messages) |
| Slack | Put metadata early in the HTML. Slackbot can request just part of the page and caches results for about 30 minutes. App unfurls can differ. | [Slack crawlers](https://api.slack.com/robots) and [unfurl types](https://docs.slack.dev/messaging/unfurling-links-in-messages/) |
| Discord | Supply a poster and direct HTTPS video. Discord documents MP4, WebM and MOV, five redirects, 50 MB and a 10-second fetch budget. | [Discord link previews](https://docs.discord.com/developers/link-previews/overview) |
| LinkedIn | Set `og:title`, `og:description`, `og:url` and `og:image`. Aim for at least 1200 × 627 and at most 5 MB. Post Inspector refreshes new shares. | [Sharing requirements](https://www.linkedin.com/help/linkedin/answer/a521928) and [refresh instructions](https://www.linkedin.com/help/linkedin/answer/a6233775) |
| WhatsApp | Use an absolute `og:image` URL, under 600 KB, at least 300 px wide and no wider than 4:1. Keep the tags in the first 300 KB of HTML. | [WhatsApp link previews](https://developers.facebook.com/documentation/business-messaging/whatsapp/link-previews) |
| Threads | Meta documents link previews on text posts. Its publishing guide does not establish how clients handle `og:video`. Threads stays in `untested_platforms`. | [Meta Threads publishing guide](https://developers.facebook.com/documentation/threads/posts) |
| Bluesky | The post stores a URL, title, description and optional thumbnail. The 1,000,000-byte limit applies to the uploaded thumbnail. Existing posts keep their cards. | [External card schema](https://github.com/bluesky-social/atproto/blob/main/packages/bsky/lexicons/app/bsky/embed/external.json) and [posting guide](https://github.com/bluesky-social/bsky-docs/blob/main/docs/advanced-guides/posts.md#website-card-embeds) |

These are predictions. The checker targets broadly compatible H.264 MP4 files with yuv420p, faststart and byte ranges. It estimates Apple's combined size from the video and poster, excluding icons. For Discord it also accepts WebM and MOV. It does not reproduce Discord's fetch timing. Discord documents video types or a player card. The project's October device test also played a direct MP4 on a regular website card.

## Architecture

1. [`server.py`](server.py) serves [`public/`](public/) and handles API calls with Python's threaded HTTP server. There is no frontend build step or database.
2. The inspector requests the page as Twitterbot and facebookexternalhit. It parses the returned HTML without running scripts and resolves media paths against the final URL.
3. The server reads PNG, JPEG, GIF and WebP headers. It checks MP4 box order and HTTP range support, then runs `ffprobe` on a temporary file for codec, pixel format, dimensions and duration.
4. The server combines those checks with [platform data](public/support.json) for JSON and Markdown. The [browser](public/index.html) uses the same verdicts and separately tests local playback, poster loading and fallback.

## Self-host

Run these commands from the repository root. The Python runtime uses only the standard library. Install FFmpeg for its `ffprobe` executable, or use the bundled [Dockerfile](Dockerfile).

### Docker

```sh
docker build -t checkmyog .
docker run --rm -p 127.0.0.1:8080:8080 -e CLIENT_IP_HEADER= checkmyog
```

### Python

Use Python 3.13 or 3.14. The process listens on all interfaces, so restrict inbound access for a private instance.

```sh
ffprobe -version
CLIENT_IP_HEADER='' POSTHOG_KEY='' python3 server.py
```

Visit [localhost:8080](http://localhost:8080/) or run `curl -fsS http://localhost:8080/healthz`. The initial check uses `PUBLIC_URL`. Keep the default for local testing. Loopback and private addresses remain off limits as inspection targets.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `PORT` | `8080` | HTTP listen port |
| `PUBLIC_URL` | `https://checkmyog.com` | Public origin for templates, example checks and API docs |
| `CLIENT_IP_HEADER` | `Fly-Client-IP` | Rate-limit identity. Set empty for direct access. Only trust a header your proxy overwrites. |
| `MAX_CONCURRENT_CHECKS` | `6` | Concurrent inspections per process. After 30 seconds waiting for a slot, the API returns 503. |
| `COUNTER_PATH` | unset | Optional counter file in a writable directory. Otherwise the total resets on restart. |
| `POSTHOG_KEY` | unset | Public PostHog project key. Leave unset to disable analytics. |
| `POSTHOG_HOST` | `https://us.i.posthog.com` | PostHog ingestion origin |

### Network and privacy

The API allows cross-origin reads. Put access controls at your proxy if your instance should be private. Restrict outbound traffic as a second layer of protection.

For each target and redirect, the server accepts only HTTP or HTTPS on ports 80 and 443. It checks all DNS answers and connects to the selected public IP while retaining the hostname for TLS. It follows up to five redirects and reads up to 2 MiB of HTML, 6 MiB of image data and 50 MiB of video.

The hosted site uses cookieless PostHog analytics. Server events include the submitted URL, client IP and user agent, with a daily hash as the visitor ID. Even without analytics, HTTP logs can include query strings. The browser also contacts media hosts directly. See [SECURITY.md](SECURITY.md) for private reporting.

## Development

```sh
python3 -m unittest discover -s tests -v
uvx ruff@0.17.8 check .
actionlint
```

The tests use local HTTP fixtures, controlled DNS answers and simulated probe output. The [test workflow](.github/workflows/test.yml) runs the suite on Python 3.13 and 3.14 and runs Ruff on 3.13. The [deploy workflow](.github/workflows/deploy.yml) calls it before deploying pushes to `main`.

If your app shows a different preview, [report the URL, device, version and date](https://github.com/twidtwid/checkmyog/issues/new?template=platform.yml). See [CONTRIBUTING.md](CONTRIBUTING.md) for source and test requirements.

[MIT](LICENSE) · Made by [Dayward AI](https://daywardai.com/?utm_source=checkmyog-github)
