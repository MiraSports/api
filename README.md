# Stream Control

Stream Control is an independent Python app that collects channel catalogue entries
from AynaOTT, Jagobd, ITCNBD, and the authorized SM IPTV GitHub M3U. It writes one
JSON file per provider plus a combined AynaOTT/Jagobd/SM IPTV catalogue and does not
modify or depend on the Worker.

Use it only for sources and streams you own or are licensed to use. The generated
files can contain signed stream URLs; keep the `data` directory private and do not
commit or publish it.

## Requirements

- Python 3.11 or newer
- FastAPI and Uvicorn (declared in `pyproject.toml`)

Install the project and its test tools in the virtual environment:

```powershell
python -m pip install -e ".[test]"
```

## Run

From this directory:

```powershell
python app.py
```

This starts the browser dashboard on port 5173. To run a one-off command-line
collection instead:

```powershell
python -m stream_control scrape
```

By default this writes:

- `data/aynaott.json`
- `data/jagobd.json`
- `data/itcnbd.json`
- `data/sm_iptv.json`
- `data/merged_channels.json`

Run one provider, set the output directory, or change the page safety limit:

```powershell
python -m stream_control scrape --provider aynaott
python -m stream_control scrape --provider sm_iptv
python -m stream_control scrape --output D:\licensed-catalogues
python -m stream_control scrape --max-pages 100
```

## Browser dashboard

Start the private dashboard from this directory:

```powershell
python app.py
```

Open `http://127.0.0.1:5173`. The first run creates a strong admin password in
`data/.admin-password` and prints it once in the server console. The username is
`admin`. You can choose a password by setting `STREAM_CONTROL_PASSWORD` before
starting the dashboard or by editing `data/.admin-password`. Short passwords are
accepted for convenience but are unsafe when the dashboard is reachable through a
public tunnel. By default the dashboard accepts local browser origins. Cloudflare HTTPS Tunnel
requests are also accepted automatically when the proxy provides its HTTPS
forwarding headers; no tunnel hostname setting is needed. Keep Uvicorn bound to
`127.0.0.1` and configure the Tunnel origin service as `http://127.0.0.1:5173`.
Admin password authentication remains enabled. Do not expose the local port
directly to the internet.

## Deploy on Railway

Railway builds with the root `Dockerfile` and starts the app with `python app.py`.
The app listens on Railway's injected `PORT`. The Dockerfile sets the public bind
address, forwarded-proxy trust, and data directory. Add these service variables
in Railway (never commit secrets):

| Variable | Value |
| --- | --- |
| `STREAM_CONTROL_PASSWORD` | A strong, private admin password |
| `STREAM_CONTROL_ALLOWED_ORIGINS` | Exact public HTTPS origin, e.g. `https://your-service.up.railway.app` |

Generate the Railway domain first, then set its exact HTTPS origin in
`STREAM_CONTROL_ALLOWED_ORIGINS` if using a custom domain. The generated
`RAILWAY_PUBLIC_DOMAIN` is detected and allowed automatically. Configure the
service health check path as `/healthz`. Add a Railway Volume mounted at `/app/data` so scraped catalogues
survive deploys and restarts. Keep one replica because the 30-minute scraper runs
inside the app process. After the first deployment, sign in and run **Collect all**
once; scheduled collection then runs every 30 minutes.

The dashboard can collect one provider or all configured providers, show the current
job and saved catalogue counts, and download provider JSON or the combined catalogue.
When the app stays running, it automatically collects all providers every 30
minutes, starting 30 minutes after startup. If a manual or scheduled collection is
already running, that scheduled run is skipped. Only one collection job runs at a
time. Browser actions and catalogue downloads require admin authentication.
Use the console output or `data/.admin-password` for the generated admin password;
keep that password private.

Each provider JSON document includes `provider`, `scraped_at`, `complete`,
`channel_count`, `channels`, and `failures`. Files are written atomically. Jagobd's
JSON is updated after each page, while the other providers save after their
catalogue request completes. Per-channel Jagobd player/playlist errors are listed in
`failures`; the document marks the scrape incomplete when any channel fails.
`merged_channels.json` is rebuilt whenever AynaOTT, Jagobd, or SM IPTV is collected.
It groups channels only when their names match after case, spacing, and punctuation
normalization; it does not guess fuzzy matches. Every grouped channel has a `sources`
array with each provider and its original stream URL, so alternative hosts remain
separate for selection by a consuming app. Its `source_catalogues` field records
which inputs are missing or incomplete, and `source_count` reports the number of
provider stream entries across all grouped channels. Verified full-name, abbreviation,
and spelling aliases are maintained in `stream_control/channel_aliases.json` with
HTTPS evidence links. Quality labels such as HD or SD are not stripped globally;
they are grouped only when the alias registry explicitly confirms they are the same
channel. Numbered channels and distinct regional services (for example, Channel S
UK versus Channel S BD) remain separate.
Each merged channel also has a `path` such as `/gtv/index.m3u8`. When multiple
providers offer that channel, this path combines their available HLS variants into
one master playlist. The consuming IPTV app chooses a variant using its own
bandwidth and playback logic; this is not a guaranteed first-response race from the
viewer’s network. Provider variant playlists and media segments load directly from
their upstream hosts and do not pass through this server. If an upstream source
returns a media playlist without bitrate metadata, the master uses a 4 Mbps
bandwidth estimate for that variant.
Jagobd playlist validation accepts one provider-supplied path prefix before the
channel stream path while continuing to reject additional path segments.
Jagobd requests use the Worker-compatible browser-style User-Agent. If a new
Jagobd scrape returns fewer than half the channels in an existing catalogue of
at least 10 channels, the dashboard and CLI keep the previous JSON instead.

The AynaOTT catalogue API is paginated and collected until its `has_more` flag is
false. Jagobd posts are fetched and scraped one page at a time; the dashboard
atomically updates `data/jagobd.json` after each page and shows page progress.
ITCNBD channel cards are read from its catalogue HTML. ITCNBD catalogue URLs are
saved without query tokens; the playback route refreshes them when requested.

## Play channels through your VPS domain

The app can serve the saved channels on the same domain as the dashboard. Put a TLS
reverse proxy in front of the local app; for example, with Caddy:

```caddyfile
tv.example.com {
    reverse_proxy 127.0.0.1:5173
}
```

Before starting Stream Control, allow the exact HTTPS origin if you are using a
reverse proxy other than the built-in Cloudflare Tunnel handling:

```powershell
$env:STREAM_CONTROL_ALLOWED_ORIGINS = "https://tv.example.com"
python app.py
```

Playlist URLs are public and do not require a playback token. The app remains
bound to `127.0.0.1:5173`; expose it through a TLS reverse proxy or Cloudflare
Tunnel, not directly through the app port. Dashboard and management routes still
require the admin password.

Use the channel's `path` from its provider JSON. Playlist endpoints are public
wherever the app is reachable, including punctuation-free channel-name aliases.
For example, AynaOTT's `T Sports HD` channel can be played at:

```text
http://localhost:5173/tsportshd/index.m3u8
```

The dashboard's **Combined channels** list shows URLs using the domain currently
open in the browser. Search for a channel, copy an individual link, or copy all
combined channel URLs as newline-separated text.

For access through an external domain, use the channel path without a token:

```text
https://tv.example.com/channel-slug/index.m3u8
https://tv.example.com/channel-slug/mono.m3u8
https://tv.example.com/channel-slug/stereo.m3u8
```

Use that URL as the source in the destination website's existing HLS-capable
player. A multi-provider `index.m3u8` returns a combined HLS master playlist;
single-provider paths and provider-specific URLs redirect to their source playlist.
The consuming player—not Stream Control—chooses among master-playlist variants, so
the result depends on that app’s selection logic and is not guaranteed to be the
fastest responding provider. ITCNBD tokens and Jagobd signed playlist URLs are
refreshed when resolving provider-specific links. Direct media access depends on
provider CORS and Referer behavior; some sources may reject it. If
the same slug exists in more than one provider, select one explicitly, such as
`?provider=jagobd`. Playback only resolves saved catalogue
entries; it is not an arbitrary URL proxy. Desktop Chrome does not natively
render raw HLS manifests; the destination website needs its own HLS-capable
player.

## Tests

```powershell
python -m unittest discover -s tests -v
```
