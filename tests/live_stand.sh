#!/bin/bash
# Одноразовый стенд для живой проверки: Mattermost + PostgreSQL + бот из этой папки.
#   tests/live_stand.sh up    — поднять, создать пользователей, запустить бота
#   tests/live_stand.sh down  — удалить всё, что создал up
# Рабочие .env и data не используются: бот работает из копии во временной папке.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
DIR=${LIVE_DIR:-${TMPDIR:-/tmp}/votebot_live}
MM=votebot-live-mm PG=votebot-live-pg NET=votebot-live IMAGE=${MM_IMAGE:-mattermost/mattermost-team-edition:11.10.1}
MM_PORT=8075 BOT_PORT=8095 AI_PORT=18099
compose() { docker compose -p votebot-live --project-directory "$DIR/bot" -f "$DIR/bot/docker-compose.yml" "$@"; }

down() {
  [ -f "$DIR/bot/.env" ] && compose down -v --remove-orphans 2>/dev/null || true
  docker rm -f -v $MM $PG >/dev/null 2>&1 || true
  docker network rm $NET >/dev/null 2>&1 || true
  rm -rf "$DIR"
}

up() {
  down        # остатки прошлого прогона; чужие контейнеры он не трогает
  if docker ps -a --format '{{.Names}}' | grep -qxE 'mm-votebot|mm-votebot-postgres'; then
    echo "Контейнеры mm-votebot уже есть — живую проверку не запускаю, чтобы их не задеть."; exit 1
  fi
  mkdir -p "$DIR/bot"
  PASSWORD="Aa1!$(openssl rand -hex 12)"
  docker network create $NET >/dev/null
  docker run -d --name $PG --network $NET -e POSTGRES_USER=mm -e POSTGRES_PASSWORD=mm -e POSTGRES_DB=mm postgres:16-alpine >/dev/null
  docker run -d --platform linux/amd64 --name $MM --network $NET -p 127.0.0.1:$MM_PORT:8065 \
    -e MM_SQLSETTINGS_DRIVERNAME=postgres -e "MM_SQLSETTINGS_DATASOURCE=postgres://mm:mm@$PG:5432/mm?sslmode=disable" \
    -e MM_SERVICESETTINGS_SITEURL=http://localhost:$MM_PORT -e MM_SERVICESETTINGS_ENABLELOCALMODE=true \
    -e MM_SERVICESETTINGS_ENABLEBOTACCOUNTCREATION=true -e MM_SERVICESETTINGS_ENABLEUSERACCESSTOKENS=true \
    -e MM_SERVICESETTINGS_ALLOWEDUNTRUSTEDINTERNALCONNECTIONS=host.docker.internal \
    -e MM_RATELIMITSETTINGS_ENABLE=false $IMAGE >/dev/null
  for _ in $(seq 60); do curl -sf http://localhost:$MM_PORT/api/v4/system/ping >/dev/null && break; sleep 2; done
  ctl() { docker exec $MM mmctl --local "$@"; }
  ctl team create --name test --display-name Test >/dev/null
  for u in boss u1 u2 u3 u4 u5 u6; do
    ctl user create --email $u@test.io --username $u --password "$PASSWORD" >/dev/null
  done
  ctl team users add test boss u1 u2 u3 u4 u5 u6 >/dev/null
  ctl user create --email root@test.io --username root --password "$PASSWORD" --system-admin >/dev/null
  # Бота и токен создаёт тестовый системный админ: mmctl --local этого не умеет.
  TOKEN=$(PASSWORD="$PASSWORD" API="http://localhost:$MM_PORT/api/v4" python3 - <<'PY'
import json, os, urllib.request as r
api, head = os.environ["API"], {"Content-Type": "application/json"}
def call(path, body):
    resp = r.urlopen(r.Request(api + path, json.dumps(body).encode(), head))
    return resp.headers, json.loads(resp.read())
h, _ = call("/users/login", {"login_id": "root", "password": os.environ["PASSWORD"]})
head["Authorization"] = "Bearer " + h["Token"]
bot = call("/bots", {"username": "votebot", "display_name": "Розыгрыш"})[1]["user_id"]
print(call(f"/users/{bot}/tokens", {"description": "live"})[1]["token"])
PY
)

  tar -C "$ROOT" --exclude .git --exclude .venv --exclude .env --exclude data --exclude archive \
    --exclude docs --exclude materials --exclude __pycache__ -cf - . | tar -C "$DIR/bot" -xf -
  read -r START END <<< "$(python3 -c "
from datetime import datetime, timedelta, timezone as t
n = datetime.now(t.utc); f = '%d.%m.%Y'
print((n - timedelta(days=1)).strftime('%Y-%m-%dT%H:%M'), (n + timedelta(seconds=${LIVE_COLLECT_SECONDS:-100})).strftime('%Y-%m-%dT%H:%M:%S'))")"
  cat > "$DIR/bot/.env" <<ENV
URL=host.docker.internal
MM_SCHEME=http
MM_PORT=$MM_PORT
BOT_TOKEN=$TOKEN
BOT_USERNAME=votebot
ADMIN_USERNAME=boss
PROMO_START=${START/T/ }
PROMO_END=${END/T/ }
SELECTION_DELAY_MINUTES=0
WINNERS_COUNT=3
BOT_PUBLIC_URL=http://host.docker.internal:$BOT_PORT
BOT_HOST_PORT=$BOT_PORT
BUTTON_SECRET=$(openssl rand -hex 16)
POSTGRES_PASSWORD=$(openssl rand -hex 16)
PGDATA_VOLUME=votebot_live_pgdata
MAGNIT_API_URL=http://host.docker.internal:$AI_PORT
MAGNIT_API_KEY=test
AI_WINDOW_START=00:00
AI_WINDOW_END=23:59
BROADCAST_DELAY_MS=1500
ENV
  umask 077; printf '{"url": "http://localhost:%s", "password": "%s", "ai_port": %s, "end": "%s"}' \
    $MM_PORT "$PASSWORD" $AI_PORT "$END" > "$DIR/live.json"
  PIP_INDEX_URL=${PIP_INDEX_URL:-https://pypi.org/simple} PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST:-pypi.org} compose build -q
  echo "Стенд готов: $DIR. Дальше: LIVE_DIR=$DIR python tests/live_run.py"
}
"${1:?up или down}"
