# agy-family-usage-server

English | [简体中文](README.zh-CN.md)

Self-hosted board for [agy-family-usage](https://github.com/sprooc/agy-family-usage): it receives usage reports and quota snapshots from the plugin and serves the "AGY Usage" leaderboard.

- One Python file (`server.py`, standard library only, Python 3.10+) with SQLite storage
- One static page (`index.html`, no build step, no external requests)
- Model names, prices and quota groups in `models_catalog.json`, reloaded automatically when the file changes

## Board

- Date range: today, last 7 / 30 / 90 days, or a custom range; totals in USD or tokens
- Usage chart: stacked bars per member or per model (1h / 5h / 1d buckets), with the weekly quota line of the selected quota group on a second axis; table view
- Ranking, current quota (weekly and 5h, with reset countdowns), and time-of-day heatmap
- English / Chinese UI; the shared token is kept in the browser's local storage

## API

Everything is served under `BOARD_BASE_PATH` (default `/agy-board`). All `/api/*` routes need `Authorization: Bearer <BOARD_SHARED_TOKEN>`.

| Route | Description |
|---|---|
| `GET /` | Dashboard |
| `GET /healthz` | Liveness probe (no token) |
| `GET /api/board` | Rankings, time series, time-of-day stats and quota. Query: `range=today\|7d\|30d\|90d` or `from=YYYY-MM-DD&to=YYYY-MM-DD` (up to 366 days), `gran=1h\|5h\|1d` |
| `GET /api/models` | The model catalog |
| `POST /api/report` | Usage from one device. Each day in the body is that device's full snapshot and replaces what it sent before (an empty day clears it) |
| `POST /api/quota` | A weekly / 5h quota snapshot |

Dates and hours are in `Asia/Shanghai`. Request bodies are limited to 512 KiB. The server never receives emails, prompts or file paths; see the plugin's README for the exact payloads.

## Configuration

Environment variables:

| Variable | Default |
|---|---|
| `BOARD_SHARED_TOKEN` | required; the server refuses to start without it |
| `BOARD_BIND_HOST` / `BOARD_PORT` | `127.0.0.1` / `18787` |
| `BOARD_BASE_PATH` | `/agy-board` |
| `BOARD_DB_PATH` | `/opt/agy-family-board/data/board.db` |
| `BOARD_MODELS_PATH` | `/opt/agy-family-board/models_catalog.json` |
| `BOARD_INDEX_PATH` | `index.html` next to `server.py` |

## Run locally

```bash
BOARD_SHARED_TOKEN=dev BOARD_DB_PATH=./data/board.db BOARD_MODELS_PATH=./models_catalog.json python3 server.py
# open http://127.0.0.1:18787/agy-board/ and enter the token "dev"
```

## Deploy

`deploy.sh` installs the board on a Linux server with systemd and Nginx over SSH. It keeps an existing token and database, so it is safe to re-run for upgrades.

```bash
cat > deploy.env <<'CONF'           # local only, ignored by git
DEPLOY_HOST=root@board.example.com
NGINX_SITE_CONF="/etc/nginx/sites-enabled/default"
CONF
./deploy.sh
```

- The first deploy writes `/opt/agy-family-board/.env` with a random `BOARD_SHARED_TOKEN`. Read it on the server and share it with the group, together with `https://<host>/agy-board`.
- Nginx routing goes into `/etc/nginx/snippets/agy-board.conf`. `deploy.sh` adds `include /etc/nginx/snippets/agy-board.conf;` to the first `server` block of each file in `NGINX_SITE_CONF` (with a backup). Leave `NGINX_SITE_CONF` empty to add that line yourself.
- Serve the board over HTTPS: the token is sent with every request.

## Model catalog

`models_catalog.json` has these parts:

- `enum_aliases`: reported model keys or numeric IDs → canonical model keys. Clients name models from Antigravity's labels (`Gemini 4 Neon (XHigh)` → `gemini-4-neon`), so this is mostly for labels that are not model names (`orchestrator-neon`) and for rows that arrive as `model-<id>`. Google reassigns numeric IDs over time, so ID entries are a best-effort fallback. Changes re-label and re-price stored reports at once.
- `legacy_aliases`: renames that apply only to rows reported by clients older than `before_client_version`, for model names an old client got wrong. Plugin versions before 1.3.0 reported Gemini 4 Neon as `gemini-3.8-flash` and Gemini 4 Carbon as `gemini-3.1-flash-lite`.
- `models`: display name, provider and price (USD per million input / output / cache-read / thinking tokens) per canonical key.
- `quota_groups`: which `agy usage` quota group a model draws from, matched by provider and then by ID prefix (a model entry can also set `quota_group`). The board uses this to show one group's usage under that group's quota line.

New models only need a catalog update; the plugin does not change.

## Tests

The end-to-end tests live in the plugin repository and start this server. Clone both repositories side by side and run `node tests/verify.mjs` in the plugin repository.
