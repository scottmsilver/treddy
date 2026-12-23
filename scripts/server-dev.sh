#!/usr/bin/env bash
# Runs the sync server and a fake Google sign-in on this computer, with a throwaway database.
# Open http://localhost:8791 and pick who to be.
# With --with-runs, the owner already has a household, a treadmill and 59 invented runs.
set -euo pipefail
cd "$(dirname "$0")/../server"
cargo build --bin treddy-sync --example fake_broker

DATA="$(mktemp -d)"
export PUBLIC_BASE_URL="http://localhost:${SERVER_PORT:-8791}"
export BROKER_URL="http://127.0.0.1:${BROKER_PORT:-8792}"
export BROKER_APP_SLUG=treddy-sync
export BROKER_HANDOFF_SECRET="local-only-not-a-real-secret-0000"
export DB_PATH="$DATA/treddy.db" BACKUP_DIR="$DATA/backups"
export OWNER_EMAIL=owner@example.com
export LISTEN_ADDR="127.0.0.1:${SERVER_PORT:-8791}"
export FAKE_EMAILS=owner@example.com,guest@example.com,stranger@example.com

./target/debug/examples/fake_broker &
BROKER=$!
trap 'kill "$BROKER" 2>/dev/null; rm -rf "$DATA"' EXIT
if [[ "${1:-}" == --with-runs ]]; then
  (
    until curl -sf "$PUBLIC_BASE_URL/readyz" >/dev/null; do sleep 0.2; done
    python3 ../scripts/server_dev_runs.py "$PUBLIC_BASE_URL" "$OWNER_EMAIL"
  ) &
fi
echo "Open $PUBLIC_BASE_URL"
./target/debug/treddy-sync
