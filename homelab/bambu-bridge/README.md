# Bambu Bridge

Small self-hosted service that keeps a persistent local MQTT connection to a
Bambu Lab printer (A1 / A1 mini / P1 / X1) and exposes its live status as JSON
over HTTP. Run it on a homelab host next to the printer and publish it through a
Cloudflare Tunnel so the **Desktop Widget** extension can display print progress
from anywhere.

```
printer --MQTT(LAN)--> bambu-bridge --HTTPS+token--> cloudflared --> widget
```

## Requirements

- Printer reachable on the LAN with **LAN mode** enabled (Settings → Network on
  the printer), or **Developer Mode** on newer firmware. You also need the LAN
  **access code** and the printer **serial number** (both shown in the network
  settings).
- Docker + Docker Compose on the homelab host.
- For A1 / A1 mini: local MQTT only works in LAN mode / Developer Mode.

## Quick start

```bash
cd homelab/bambu-bridge
cp .env.example .env
# edit .env: BAMBU_IP, BAMBU_SERIAL, BAMBU_ACCESS_CODE
# (leave API_TOKEN=auto — the bridge generates and prints one for you)
docker compose up -d --build
```

Read the generated token from the logs and paste it into the widget:

```bash
docker compose logs bambu-bridge | grep -A3 "API token"
```

You should see a banner like:

```
========================================================================
Bambu Bridge API token (newly generated token saved to /app/data/api_token)

    d4011aa986a0043ac1f10a31c45e1944eee00703afaf31896ff5fe153d2389ec

Paste it into: Preferences -> Bambu Lab -> Bearer token
========================================================================
```

The token is generated once and persisted (`API_TOKEN_FILE`, backed by the
`bambu-data` volume), then printed on every start — so it stays stable across
restarts. Set `API_TOKEN` explicitly in `.env` if you prefer to choose your own.

Test without a printer first:

```bash
# set BAMBU_MOCK=1 in .env, then:
docker compose up -d --build
TOKEN=$(docker compose exec -T bambu-bridge cat /app/data/api_token)
curl -s -H "Authorization: Bearer $TOKEN" http://localhost:8083/status | jq
```

## Endpoints

| Method | Path      | Auth         | Description                          |
| ------ | --------- | ------------ | ------------------------------------ |
| GET    | `/health` | Bearer token | Liveness + MQTT connection state     |
| `GET`  | `/status` | Bearer token | Normalized printer + job status JSON |
| `GET`  | `/camera/frame` | Bearer token | Latest camera JPEG (see below) |
| `GET`  | `/timelapse` | Bearer token | Recorded print jobs |
| `GET`  | `/timelapse/{key}/video` | Bearer token | Rendered MP4 of one job |
| `POST` | `/control/{action}` | Bearer token + `BAMBU_CONTROL=1` | `pause`, `resume`, `stop`, `light_on`, `light_off` |
| `POST` | `/print?filename=&plate=1&use_ams=false&ams_slot=&bed_leveling=true&flow_cali=false&vibration_cali=false&timelapse=false` | Bearer token + `BAMBU_CONTROL=1` | Body: sliced `.gcode.3mf`; uploads over FTPS and starts it |
| `GET`  | `/power` | Bearer token | Home Assistant plug state |
| `POST` | `/power/{on\|off}` | Bearer token + `BAMBU_CONTROL=1` | Switch the printer plug |

### Control (pause, light, print, power)

Off unless `BAMBU_CONTROL=1`: without it every control call answers `403`, so a
leaked token can only read. The printer itself must have **Developer Mode** on
(LAN Only + Developer Mode on the printer screen), otherwise it rejects
third-party print commands with HMS `0500-0500-0001-0007`.

- Commands are checked against the current state first and refused with `409`
  when they make no sense: `pause` only while RUNNING/PREPARE, `resume` only
  while PAUSE, `stop` only while PREPARE/RUNNING/PAUSE, `/print` only when the
  printer reports IDLE, FINISH or FAILED. `503` when the printer is not connected, `502` when
  the printer (or Home Assistant) rejects the command.
- `/print`: body is the raw file (`Content-Type: application/octet-stream`, max
  200 MB, must be a zip). `filename` is sanitized to `[A-Za-z0-9 ._-]` and saved
  as `<stem>.gcode.3mf`; the printer reports that stem as the job name, which
  the ProtoPrime app uses to match the job to an order part. External spool by
  default (`use_ams=false`, mapping `[-1]`); pass `use_ams=true&ams_slot=N` for AMS.
  The bridge sends the MQTT `print.project_file` command itself (bambulabs_api
  would force vibration calibration on). Only bed leveling runs by default:
  `bed_leveling=true`, `flow_cali=false`, `vibration_cali=false`, `timelapse=false`
  (`layer_inspect` is always false). Set a flag to `true` to run that calibration.
  Response: `{"ok": true, "file": "<name>", "plate": 1}`.
- Power: set `HA_URL`, `HA_TOKEN` (long-lived token) and `HA_PRINTER_SWITCH`
  (e.g. `switch.printer_plug`). `/power/off` works only when the
  last reported state is IDLE, FINISH or FAILED. It is also refused when the state is
  unknown (just after a bridge restart) or the link dropped mid-print; use the plug
  itself to force it. `/power` returns `{"configured": bool, "control": bool, "state": "on"|"off"|null}`.
- `/status` gains `"light": "on"|"off"|null` and
  `"controls": {"enabled": bool, "actions": [...], "print": bool, "power": bool}`.

### Camera and timelapse

The camera is opened only while the printer prints (PREPARE/RUNNING/PAUSE) or
while someone polls `/camera/frame` (each call keeps it open 30 s more). Without
either, the connection is closed and the last frame is dropped.

- `/camera/frame`: `200 image/jpeg` with `X-Captured-At: <epoch seconds>` and
  `Cache-Control: no-store`; `202 {"ok": true, "warming": true}` until the first
  frame arrives (about 3 s on an A1 mini).
- `/status` gains `"camera": {"active": bool, "last_frame_at": float|null}`.
- While printing, one JPEG per new layer is saved under `data/timelapse/<key>/`
  (`key` = `YYYYMMDDTHHMMSS_<file>`, UTC start). When the job ends (FINISH,
  FAILED, or IDLE after printing) a closing frame is added and ffmpeg
  (`nice 19`, one thread, H.264 CRF 28, max 1280 px wide, 30 fps) renders
  `<key>.mp4`; the frames are then deleted.
- `/timelapse` returns `{"ok": true, "jobs": [{key, file, started_at, ended_at,
  result, frames, video_ready}]}`, newest first.
- Retention: videos 7 days, unrendered frame folders 2 days.

Tests: `docker run --rm -v "$PWD":/app -w /app bambu-bridge:latest sh -c "pip install -q -r requirements-dev.txt && python -m pytest -q"`

Auth header: `Authorization: Bearer <API_TOKEN>`.

### `/status` response

```json
{
  "ok": true,
  "connected": true,
  "updated": 1730000000,
  "printer": {"name": "A1 mini", "model": "A1 mini", "online": true, "wifi": "-56dBm"},
  "job": {
    "state": "RUNNING",
    "file": "benchy.gcode.3mf",
    "progress": 42,
    "remaining_min": 37,
    "layer": 85,
    "total_layers": 200,
    "speed_level": 2,
    "speed": "Sport",
    "error_code": 0
  },
  "temperatures": {
    "nozzle": 218.5, "nozzle_target": 220.0,
    "bed": 59.4, "bed_target": 60.0, "chamber": null
  },
  "filament": {"ams": [{"unit": 0, "slot": 0, "type": "PLA", "color": "#e03030", "active": true}], "active": 0}
}
```

## Expose through Cloudflare Tunnel

With `cloudflared` installed on the same host:

```bash
cloudflared tunnel login
cloudflared tunnel create bambu-bridge
cloudflared tunnel route dns bambu-bridge bambu.example.com
```

`~/.cloudflared/config.yml`:

```yaml
tunnel: bambu-bridge
credentials-file: /home/you/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: bambu.example.com
    service: http://localhost:8083
  - service: http_status:404
```

```bash
cloudflared tunnel run bambu-bridge
```

Then in the widget preferences set the endpoint to
`https://bambu.example.com` and paste the token printed in the bridge log.

## Security notes

- Always send the `Authorization: Bearer` token; the tunnel alone does not
  authenticate clients. Consider adding **Cloudflare Access** on top.
- The token and access code are secrets. Do not commit `.env`.
- With `BAMBU_CONTROL=1` the token can start and stop prints and switch the
  printer's power. Keep it off unless you need it, and protect the token like a
  password. With `BAMBU_CONTROL=0` (default) the API is read-only, but the token
  still gives access to the camera.

## Run without Docker

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
set -a; . ./.env; set +a
uvicorn app:app --host 0.0.0.0 --port "${PORT:-8083}"
```

## Troubleshooting

Check the container first:

```bash
docker compose ps          # is it Up, or Restarting/Exited?
docker compose logs -f     # the startup banner prints the API token
curl -s http://localhost:8083/            # should return {"service":"bambu-bridge",...}
TOKEN=$(docker compose exec -T bambu-bridge cat /app/data/api_token)
curl -s -H "Authorization: Bearer $TOKEN" http://localhost:8083/health
```

> If `docker compose ps` shows the container is up but `curl` gets
> `connection refused`, the published port and `PORT` disagree — the container
> must listen on the same port that Compose publishes (`8083` here).

- **Cloudflare returns `502` / "error code: 502"**: the tunnel is up but the
  origin is not answering. The container is stopped, crashed, or cloudflared
  points at the wrong port. Run the commands above; if `docker compose logs`
  shows `missing required environment variables`, you are not in mock mode —
  set `BAMBU_MOCK=1` **inside `.env`** (a `BAMBU_MOCK=1 docker compose up`
  prefix does not reach the container).
- **`401 unauthorized`**: the `API_TOKEN` in `.env` differs from the widget.
- **Root `/` works but `/health` returns 401**: expected — `/` is public, the
  rest needs the token.
- **Printer shows offline while the bridge is up**: the bridge cannot reach the
  printer's MQTT (wrong IP/serial/access code, or LAN-only/Developer Mode off).
