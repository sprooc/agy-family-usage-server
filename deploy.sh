#!/usr/bin/env bash
# Deploys the board to a Linux server over SSH (systemd + Nginx), keeping an existing token and database.
#
#   DEPLOY_HOST=root@your-server ./deploy.sh
#
# Settings come from the environment, or from a local `deploy.env` next to this script (not committed):
#   DEPLOY_HOST        SSH target, e.g. root@board.example.com              (required)
#   NGINX_SITE_CONF    space-separated Nginx files whose (first) `server { ... }` block should serve
#                      /agy-board/. Each gets `include /etc/nginx/snippets/agy-board.conf;` unless it
#                      already routes /agy-board/. Leave empty to add the include yourself.
#   REMOTE_DIR         install directory (default /opt/agy-family-board)
#   BOARD_PORT         local port for the Python server (default 18787)
set -euo pipefail

LOCAL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "${LOCAL_DIR}/deploy.env" ]; then
  # shellcheck disable=SC1091
  source "${LOCAL_DIR}/deploy.env"
fi
: "${DEPLOY_HOST:?Set DEPLOY_HOST (e.g. root@your-server), in the environment or in deploy.env}"
REMOTE_DIR="${REMOTE_DIR:-/opt/agy-family-board}"
BOARD_PORT="${BOARD_PORT:-18787}"
NGINX_SITE_CONF="${NGINX_SITE_CONF:-}"
SERVICE_NAME="agy-family-board"

echo "[1/5] Preparing ${REMOTE_DIR} on ${DEPLOY_HOST}..."
ssh -o ConnectTimeout=10 "${DEPLOY_HOST}" "mkdir -p '${REMOTE_DIR}/data' && chmod 700 '${REMOTE_DIR}/data'"

echo "[2/5] Uploading server files..."
scp -q "${LOCAL_DIR}/server.py" "${LOCAL_DIR}/index.html" "${LOCAL_DIR}/models_catalog.json" "${DEPLOY_HOST}:${REMOTE_DIR}/"

echo "[3/5] Ensuring ${REMOTE_DIR}/.env (a new random token is generated only on first deploy)..."
ssh "${DEPLOY_HOST}" "REMOTE_DIR='${REMOTE_DIR}' BOARD_PORT='${BOARD_PORT}' bash -s" <<'EOF'
set -euo pipefail
ENV_FILE="${REMOTE_DIR}/.env"
if [ -f "$ENV_FILE" ]; then
  echo "Keeping the existing .env and token."
  exit 0
fi
TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
umask 077
cat > "$ENV_FILE" <<ENVEOF
BOARD_BIND_HOST=127.0.0.1
BOARD_PORT=${BOARD_PORT}
BOARD_DB_PATH=${REMOTE_DIR}/data/board.db
BOARD_MODELS_PATH=${REMOTE_DIR}/models_catalog.json
BOARD_INDEX_PATH=${REMOTE_DIR}/index.html
BOARD_BASE_PATH=/agy-board
BOARD_SHARED_TOKEN=${TOKEN}
ENVEOF
echo "Generated a new token; read it on the server with: grep BOARD_SHARED_TOKEN ${ENV_FILE}"
EOF

echo "[4/5] Installing and starting ${SERVICE_NAME}.service..."
ssh "${DEPLOY_HOST}" "REMOTE_DIR='${REMOTE_DIR}' SERVICE_NAME='${SERVICE_NAME}' bash -s" <<'EOF'
set -euo pipefail
cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<UNIT
[Unit]
Description=agy usage leaderboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=${REMOTE_DIR}/.env
WorkingDirectory=${REMOTE_DIR}
ExecStart=/usr/bin/python3 ${REMOTE_DIR}/server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --quiet "${SERVICE_NAME}.service"
systemctl restart "${SERVICE_NAME}.service"
sleep 1
systemctl is-active --quiet "${SERVICE_NAME}.service"
EOF

echo "[5/5] Configuring Nginx (/etc/nginx/snippets/agy-board.conf)..."
ssh "${DEPLOY_HOST}" "BOARD_PORT='${BOARD_PORT}' NGINX_SITE_CONF='${NGINX_SITE_CONF}' python3 -" <<'PY'
import datetime, os, re, shutil, subprocess

port = os.environ['BOARD_PORT']
snippet_path = '/etc/nginx/snippets/agy-board.conf'
include_line = f'include {snippet_path};'
os.makedirs(os.path.dirname(snippet_path), exist_ok=True)
with open(snippet_path, 'w', encoding='utf-8') as f:
    f.write(f'''# agy usage board (managed by deploy.sh)
location = /agy-board {{ return 302 /agy-board/; }}
location ^~ /agy-board/ {{
    client_max_body_size 640k;
    proxy_pass http://127.0.0.1:{port};
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 15s;
}}
''')

ts = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
for conf in os.environ.get('NGINX_SITE_CONF', '').split():
    txt = open(conf, encoding='utf-8').read()
    if include_line in txt or 'location ^~ /agy-board/' in txt:
        print('Already routes /agy-board/:', conf)
        continue
    match = re.search(r'server\s*\{', txt)
    if not match:
        raise SystemExit(f'No server block found in {conf}')
    shutil.copy2(conf, f'{conf}.bak-{ts}')
    txt = txt[:match.end()] + f'\n    {include_line}' + txt[match.end():]
    open(conf, 'w', encoding='utf-8').write(txt)
    print('Added the include to', conf)
if not os.environ.get('NGINX_SITE_CONF'):
    print(f'NGINX_SITE_CONF is empty: add `{include_line}` to your server block yourself.')

subprocess.run(['nginx', '-t'], check=True, capture_output=True)
subprocess.run(['systemctl', 'reload', 'nginx'], check=True)
print('Nginx reloaded.')
PY

echo "Deployed. Health check:"
ssh "${DEPLOY_HOST}" "curl -fsS http://127.0.0.1:${BOARD_PORT}/healthz && echo"
