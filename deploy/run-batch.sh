#!/bin/sh
# Start a batch, or resume it if its manifest already exists. Intended for a service manager
# that restarts the process after a crash or reboot. Extra arguments apply to a new batch only.
#
#   BATCH_DIR=recordings/live-kxbtc15m deploy/run-batch.sh --series KXBTC15M --sessions 2000 \
#       --max-minutes 43200 --on-clock-jump continue
set -eu
: "${BATCH_DIR:?set BATCH_DIR to the batch directory}"
PYTHON=${PYTHON:-python3}
cd "$(dirname "$0")/.."
if [ -f "$BATCH_DIR/batch.json" ]; then
    exec "$PYTHON" paper.py batch --resume --directory "$BATCH_DIR"
fi
exec "$PYTHON" paper.py batch --directory "$BATCH_DIR" "$@"
