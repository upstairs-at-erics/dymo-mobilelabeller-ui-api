# Barcode Labeller

A lightweight Flask web app and REST API for printing barcode labels directly to a **DYMO MobileLabeler** over Bluetooth (Classic RFCOMM) on Linux. No web login and no database.

Labels are rendered at 300 dpi with tight end margins by default (2.0 mm each end, 0.25 mm narrowest bar, length auto-fitted to the barcode) across all five DYMO D1 tape widths (24, 19, 12, 9, and 6 mm).

## Pages

| Path | Description |
| --- | --- |
| `/` or `/print` | Print a label: tape width (24, 19, 12, 9, 6 mm), barcode value, symbology, optional caption, margins, fixed length override, live preview, and background print submission with toast notifications. Redirects to Discover & Pair until a printer is selected. |
| `/logs` | Live running log of the last 500 print jobs (web UI and API), saved to `data/print-log.jsonl` so it survives refreshes, restarts, and reboots. Bluetooth scans and previews are not logged. |
| `/discover` | Lists paired Bluetooth devices immediately; **Scan for printers** runs a Bluetooth Classic scan for nearby printers. Supports **Pair & select**, **Select**, **Check status**, **Ignore** / **Show all**, and **Unpair** / **Clear** (which also unpairs from BlueZ). |
| `/api` | Generate, regenerate, or revoke the API key, with copyable `curl` examples and field reference. |

## API

| Endpoint | Auth | Description |
| --- | --- | --- |
| `GET /api/health` | none | Health check, app version/architecture, and printer/key status |
| `GET /api/status` | API key | Selected printer and live status reply (`?check=false` skips the live check) |
| `POST /api/print` | API key | Print a barcode label (JSON or form body) |

Pass the API key as `X-API-Key: <key>` or `Authorization: Bearer <key>`.

### `POST /api/print` fields

| Field | Default | Description |
| --- | --- | --- |
| `code` | required | Barcode value (`value` also accepted) |
| `caption` | barcode value | Optional caption printed beside the barcode (`text` also accepted) |
| `no_text` | `false` | Hide the caption (`no_caption` also accepted) |
| `width_mm` | `24` | Tape width in mm: `24`, `19`, `12`, `9`, or `6` (`width` also accepted) |
| `type` | `code128` | Symbology: `code128`, `code39`, `ean13`, `ean8`, `upca`, `itf` (`barcode_type` also accepted) |
| `quiet_mm` | `2.0` | White margin on each end in mm, min `1.0` (`margin_mm` / `margins` also accepted) |
| `length_mm` | auto | Fixed label length in mm; omit to auto-fit (`length` also accepted) |
| `module_mm` | `0.25` | Narrowest bar width in mm |
| `dry_run` | `false` | Render and return label dimensions without printing |

Example:

```bash
curl -X POST http://<host>:8096/api/print \
  -H "X-API-Key: <key>" \
  -H "Content-Type: application/json" \
  -d '{"code": "TEST-1234", "caption": "Shelf A1", "width_mm": 24, "type": "code128", "quiet_mm": 2.0}'
```

## Run with Docker (recommended)

Copy the example Compose file and set `BIND` (and `image` or `build`) for your host:

```bash
cp docker-compose-example.yml docker-compose.yml
docker compose up -d --build
```

The container uses `debian:12.15-slim` (Debian's `python3` includes `socket.AF_BLUETOOTH` and `python3-pil`), host networking, and mounts `/run/dbus` so it can talk to the host's BlueZ Bluetooth stack, plus `./data:/app/data` for persistent state and print logs. It runs with a single gunicorn worker (`-w 1 --threads 8`) so live SSE updates and Bluetooth access stay in one process.

## Run on the host (without Docker)

Requires Python 3.11+, BlueZ (`bluetoothctl`), and access to the system D-Bus (`/run/dbus`).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
BIND=127.0.0.1 PORT=8096 gunicorn -w 1 --threads 8 --graceful-timeout 2 -b "$BIND:$PORT" wsgi:app
```

Then open `http://<host>:8096`. The app includes a web manifest and home-screen icons so it can also be installed as a PWA on iOS or desktop browsers.

## Project structure

- `app.py` — Flask routes and API endpoints
- `dymo_label.py` — 300 dpi label rendering and DYMO MobileLabeler RFCOMM printing (channel 2 status, channel 3 print data)
- `bluetooth_mgr.py` — BlueZ D-Bus discovery and `bluetoothctl` pairing/unpairing
- `state.py` — persists selected printer, API key, ignored devices, and UI preferences in `data/state.json` (mode `0600`, gitignored)
- `runlog.py` — persisted print log (`data/print-log.jsonl`, last 500 jobs) and SSE `/stream`
- `static/` — favicon, iOS home-screen icon, and PWA manifest
- `docker-compose-example.yml` — sanitised Compose template
