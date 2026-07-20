#!/bin/bash
# Entry point: run one CCA-over-rattan experiment.
#
#   sudo ./run.sh [OUT_DIR]
#
# Environment variables (all optional):
#   DURATION   transfer seconds        (default 55; trace holds 3x 20 s phases)
#   CCA        congestion control      (default bbr)
#   INTERVAL   ss sample period seconds (default 0.01 = ~100 Hz)
#
# Needs root: rattan builds network namespaces and tcpdump captures packets.
# All artifacts land under OUT_DIR (default results/run-<timestamp>).
set -euo pipefail

EXP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export EXP_DIR

DURATION="${DURATION:-55}"
CCA="${CCA:-bbr}"
INTERVAL="${INTERVAL:-0.01}"
IPERF_PORT="${IPERF_PORT:-5201}"
export DURATION CCA INTERVAL IPERF_PORT

ts="$(date +%Y%m%d-%H%M%S)"
OUT_DIR="${1:-$EXP_DIR/results/run-$ts}"
mkdir -p "$OUT_DIR/logs" "$OUT_DIR/data"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
export OUT_DIR

# --- preflight checks ---------------------------------------------------------
fail() { echo "[run] ERROR: $*" >&2; exit 1; }
command -v rattan  >/dev/null || fail "rattan not found in PATH"
command -v iperf3  >/dev/null || fail "iperf3 not found in PATH"
command -v tcpdump >/dev/null || fail "tcpdump not found in PATH"
command -v ss      >/dev/null || fail "ss (iproute2) not found in PATH"
[ "$(id -u)" -eq 0 ] || echo "[run] WARNING: not root; rattan/tcpdump usually need root." >&2

if [ "$CCA" = bbr ]; then
	avail="$(sysctl -n net.ipv4.tcp_available_congestion_control 2>/dev/null || true)"
	case " $avail " in
		*" bbr "*) : ;;
		*) echo "[run] WARNING: 'bbr' not in tcp_available_congestion_control ($avail);" >&2
		   echo "[run]          try: modprobe tcp_bbr" >&2 ;;
	esac
fi

# --- record the effective bandwidth schedule for later reference --------------
rattan run -c "$EXP_DIR/rattan.toml" \
	--visualize-trace "$((DURATION + 5))s" \
	--visualize-trace-mode csv >"$OUT_DIR/link_schedule.csv" 2>/dev/null || true

# --- capture run metadata -----------------------------------------------------
{
	echo "timestamp     : $ts"
	echo "duration_s    : $DURATION"
	echo "congestion    : $CCA"
	echo "ss_interval_s : $INTERVAL"
	echo "iperf_port    : $IPERF_PORT"
	echo "rattan        : $(rattan --version 2>/dev/null | head -1)"
	echo "iperf3        : $(iperf3 --version 2>/dev/null | head -1)"
	echo "kernel        : $(uname -r)"
} >"$OUT_DIR/run_meta.txt"

echo "[run] output -> $OUT_DIR"
echo "[run] duration=${DURATION}s cca=$CCA ss_interval=${INTERVAL}s"

# --- run the emulation --------------------------------------------------------
# left  = iperf3 server (sink);  right = iperf3 client (CCA sender + monitors).
# Child scripts read OUT_DIR / DURATION / CCA / INTERVAL from the environment;
# rattan additionally injects RATTAN_BASE (server IP) and RATTAN_ID.
RATTAN_INSTANCE_ID="$CCA-$ts" RUST_LOG=info NO_COLOR=1 rattan run \
	-c "$EXP_DIR/rattan.toml" \
	--packet-log "$OUT_DIR/data/packet.log" \
	--file-log --file-log-path "$OUT_DIR/logs/rattan.log" \
	--left  "$EXP_DIR/bin/server.sh" \
	--right "$EXP_DIR/bin/client.sh"

echo "[run] done. Analyze with:"
echo "      uv run $EXP_DIR/analyze.py \"$OUT_DIR\""

# refresh a convenience 'latest' symlink
ln -sfn "$OUT_DIR" "$EXP_DIR/results/latest" 2>/dev/null || true
