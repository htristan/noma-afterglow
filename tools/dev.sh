#!/bin/sh
# Run the service locally against the fake hub (tests/fakehub.py), never the real one:
# announces go to 127.0.0.1 only and only 127.0.0.1 may connect.
cd "$(dirname "$0")/.."
DATA=${DATA_DIR:-data-dev}
mkdir -p "$DATA"; [ -f "$DATA/config.json" ] || cp deploy/config.example.json "$DATA/config.json"
.venv/bin/python tests/fakehub.py 25988 28081 &
FAKE=$!
trap 'kill $FAKE' EXIT INT TERM
HUB_IP=127.0.0.1 HUB_PORT=28081 ANNOUNCE_TO=127.0.0.1:25988 ANNOUNCE_IP=127.0.0.1 WEB_PORT=${WEB_PORT:-18090} \
  DATA_DIR="$DATA" .venv/bin/python -m noma
