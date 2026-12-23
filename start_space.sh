#!/usr/bin/env bash
set -euo pipefail

export DATABASE_URL="${DATABASE_URL:-postgresql+psycopg://costguard@127.0.0.1:5432/costguard}"
export GATEWAY_URL="${GATEWAY_URL:-http://127.0.0.1:9000}"
export COSTGUARD_DEMO="${COSTGUARD_DEMO:-1}"

if [[ "$DATABASE_URL" == *"@127.0.0.1:5432/"* || "$DATABASE_URL" == *"@localhost:5432/"* ]]; then
  PG_BIN="$(dirname "$(find /usr/lib/postgresql -name initdb | head -n 1)")"
  mkdir -p /tmp/pgdata /tmp/pgrun
  chmod 700 /tmp/pgdata

  if [ ! -f /tmp/pgdata/PG_VERSION ]; then
    "$PG_BIN/initdb" -D /tmp/pgdata -U costguard --auth=trust --encoding=UTF8
  fi

  if ! "$PG_BIN/pg_isready" -h 127.0.0.1 -p 5432 -U costguard >/dev/null 2>&1; then
    "$PG_BIN/pg_ctl" -D /tmp/pgdata -l /tmp/pg.log -o "-k /tmp/pgrun -h 127.0.0.1 -p 5432 -c shared_buffers=32MB -c work_mem=2MB -c maintenance_work_mem=16MB -c max_connections=15" start
  fi

  for i in $(seq 1 30); do
    if "$PG_BIN/pg_isready" -h 127.0.0.1 -p 5432 -U costguard >/dev/null 2>&1; then
      break
    fi
    if [ "$i" -eq 30 ]; then
      echo "PostgreSQL failed to become ready within 30s" >&2
      cat /tmp/pg.log >&2 || true
      exit 1
    fi
    sleep 1
  done

  "$PG_BIN/createdb" -h 127.0.0.1 -p 5432 -U costguard costguard 2>/dev/null || true
fi

alembic upgrade head

if [[ "$GATEWAY_URL" == "http://127.0.0.1:9000" || "$GATEWAY_URL" == "http://localhost:9000" ]]; then
  uvicorn demo.mock_provider:app --host 127.0.0.1 --port 9000 &
  for i in $(seq 1 15); do
    if python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9000/v1/models', timeout=2)" >/dev/null 2>&1; then
      break
    fi
    if [ "$i" -eq 15 ]; then
      echo "Mock provider failed to start within 15s" >&2
      exit 1
    fi
    sleep 1
  done
fi

if [ "$COSTGUARD_DEMO" = "1" ]; then
  python -m costguard.demo_seed
fi

python -m costguard.runner &

exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-7860}"
