# media-webhook — instant Jellyfin scan + Discord notifications

A **Radarr / Sonarr → Jellyfin** webhook receiver: every import triggers an
**instant Jellyfin scan** (no more waiting for the periodic scan), then watches
the imported folder and handles the cases a plain webhook does not cover.

```
Seerr (request)
  → Radarr/Sonarr → download → import
  → webhook POST http://<host>:8199/   (Download event)
       ├─ instant Jellyfin scan
       ├─ Discord notification "📦 New content imported"
       ├─ re-scan when NEW media files show up (burst imports) ← fixes the import-vs-scan race
       └─ re-scan as soon as a sidecar subtitle (.srt, e.g. Bazarr) appears

MovieAdded / SeriesAdd (new media requested)
  └─ single check at +5 min: if nothing found → Discord notification with the reason
     (not released yet? WEB/BluRay date in the future? released but search empty →
     suggestion to switch profile or run an interactive search)
```

## Why this script

- **Instant scan**: content shows up in Jellyfin right after the import.
- **Burst-import vs scan race fixed**: a multi-episode pack imported at once is
  often scanned too early by Jellyfin (some episodes missing). The worker counts
  the media files **before** the scan (baseline), then keeps re-scanning as long
  as new files appear.
- **Subtitles**: when Bazarr drops a `.srt` after the import, Jellyfin only sees
  it on the next scan → automatic re-scan.
- **Radarr never sends `MovieAdded`** (verified on Radarr 7): a 60 s **API polling**
  loop detects newly added movies and triggers the same +5 min check. HTTP only,
  zero disk I/O.
- **No notification spam**: one check per media at +5 min (dedup of the two arrival
  paths, lock against double scheduling), and the "still nothing" notification is
  only sent when the search really came up empty.

## Installation

Requirements: Python 3 (stdlib only), `curl`, and reachable Radarr/Sonarr and Jellyfin.

```bash
sudo mkdir -p /opt/scripts/media-webhook
sudo cp scan_on_import.py /opt/scripts/media-webhook/
sudo cp media-webhook.conf.example /opt/scripts/media-webhook/media-webhook.conf
sudo nano /opt/scripts/media-webhook/media-webhook.conf   # fill in the keys
sudo chown root:<service-group> /opt/scripts/media-webhook/media-webhook.conf
sudo chmod 640 /opt/scripts/media-webhook/media-webhook.conf

sudo cp media-webhook.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now media-webhook
```

Test it:

```bash
curl -X POST -H "Content-Type: application/json" \
     -d '{"eventType":"Test"}' http://localhost:8199/
# expected log: SCAN jellyfin (import immediat) -> HTTP 204
```

## Connect Radarr / Sonarr

In **Radarr → Settings → Connect → Webhooks** (same in Sonarr):

| Field | Value |
|---|---|
| URL | `http://<script-host>:8199/` |
| Events | `On Download` + `On Upgrade` (+ `On Movie Added` in Radarr, `On Series Add` in Sonarr) |

Other events are ignored, and imports into the same folder are deduplicated for 120 s.

## Configuration

Priority: **environment variables** > `media-webhook.conf` > script defaults.
The config file path can be changed with `MEDIA_WEBHOOK_CONFIG=/path/to/conf`.

| Key | Default | Purpose |
|---|---|---|
| `PORT` | `8199` | Receiver listen port |
| `LOG_FILE` | `webhook.log` next to the script | Log file |
| `STATE_DIR` | script directory | `.movies_seen.json` state (Radarr polling bootstrap) |
| `JF_BASE_URL` | `http://localhost:8096` | Jellyfin API base URL |
| `JF_USER` / `JF_PASS` | — (required) | Jellyfin account (only used to get an API token, cached in `JF_TOKEN_FILE`) |
| `JF_TOKEN_FILE` | `jf_token` next to the script | Jellyfin token cache |
| `RADARR_URL` | `http://localhost:7878` | Radarr API base URL |
| `RADARR_API_KEY` | — (required) | Radarr API key |
| `SONARR_URL` | `http://localhost:8989` | Sonarr API base URL |
| `SONARR_API_KEY` | — (required) | Sonarr API key |
| `DISCORD_URL` | — | Discord webhook URL (optional, takes priority over the file) |
| `DISCORD_URL_FILE` | `discord_webhook_url` next to the script | File containing the Discord webhook URL |
| `DISCORD_USERNAME` | `Media Server` | Bot display name on Discord |

At startup the script refuses to run if `JF_USER`, `JF_PASS`, `RADARR_API_KEY`
or `SONARR_API_KEY` are missing.

⚠️ **Secrets**: `media-webhook.conf`, `jf_token` and the Discord URL file contain
credentials — never commit them (`chmod 640` recommended).

## Files

| File | Purpose |
|---|---|
| `scan_on_import.py` | The receiver (Python stdlib only, ~350 lines) |
| `media-webhook.conf.example` | Configuration template |
| `media-webhook.service` | Example systemd unit |

## License

MIT — see [LICENSE](LICENSE).
