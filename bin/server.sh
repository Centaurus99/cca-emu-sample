#!/bin/bash
# Runs in the LEFT namespace (data sink). Started by rattan via run.sh.
# Reads config from the environment exported by run.sh.
set -u

OUT="${OUT_DIR:?OUT_DIR not set}"
PORT="${IPERF_PORT:-5201}"
LOG="$OUT/logs"
mkdir -p "$LOG"

# Start the iperf3 server; --one-off makes it exit after the client finishes.
iperf3 -s -p "$PORT" --logfile "$LOG/iperf3-server.log" --one-off &
server_pid=$!

# Give the listener a moment to bind, then signal the client that we are ready.
sleep 0.3
touch "$OUT/.server_ready.lock"

wait "$server_pid"
