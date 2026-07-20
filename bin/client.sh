#!/bin/bash
# Runs in the RIGHT namespace (data sender). Started by rattan via run.sh.
# Waits for the server, launches the CCA-state monitors, then drives iperf3.
set -u

OUT="${OUT_DIR:?OUT_DIR not set}"
DIR="${EXP_DIR:?EXP_DIR not set}"
DURATION="${DURATION:-60}"
CCA="${CCA:-bbr}"
INTERVAL="${INTERVAL:-0.01}"
PORT="${IPERF_PORT:-5201}"
PEER="${RATTAN_BASE:?RATTAN_BASE not set (is this running under rattan?)}"

LOG="$OUT/logs"
DATA="$OUT/data"
mkdir -p "$LOG" "$DATA"

# --- wait for the server to be listening ---
for _ in $(seq 1 500); do
	[ -f "$OUT/.server_ready.lock" ] && break
	sleep 0.02
done
rm -f "$OUT/.server_ready.lock"
sleep 0.5

# --- per-packet capture for true per-segment RTT (headers only) ---
# Captured at the sender so ACK arrival vs. data departure = sender RTT.
tcpdump -i any -s 128 -w "$DATA/client.pcap" "tcp port $PORT" \
	>"$LOG/tcpdump.log" 2>&1 &
tcpdump_pid=$!

# --- high-frequency TCP/CCA state sampler ---
"$DIR/bin/monitor_ss.sh" "$DATA/ss.log" "$PEER" "$INTERVAL" "$PORT" &
mon_pid=$!

sleep 0.3

# --- the transfer under test ---
# -C sets the congestion control; -J emits per-interval JSON to the logfile.
echo "[client] iperf3 -c $PEER -p $PORT -t $DURATION -C $CCA" >"$LOG/client.log"
iperf3 -c "$PEER" -p "$PORT" -t "$DURATION" -C "$CCA" -i 0.1 -J \
	--logfile "$LOG/iperf3-client.json"
rc=$?

# --- stop the monitors, let pcap flush ---
kill "$mon_pid" 2>/dev/null
sleep 0.5
kill -INT "$tcpdump_pid" 2>/dev/null
wait "$tcpdump_pid" 2>/dev/null

echo "[client] finished rc=$rc" >>"$LOG/client.log"
exit "$rc"
