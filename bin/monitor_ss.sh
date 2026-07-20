#!/bin/bash
# High-frequency `ss` sampler for the sending TCP socket.
# Runs in the RIGHT namespace (sender side), started by client.sh.
#
# Emits one line per socket sample:  <unix_ts_seconds>\t<ss -ti oneline>
# The raw ss text is preserved verbatim so analyze.py can (re)parse every
# BBR/TCP field (cwnd, unacked/inflight, pacing_rate, delivery_rate, srtt,
# minrtt, bbr bw/mrtt/pacing_gain/cwnd_gain, retrans, ...).
set -u

OUT_FILE="${1:?usage: monitor_ss.sh <out_file> <peer_ip> [interval_s] [port]}"
PEER="${2:?peer ip required}"
INTERVAL="${3:-0.01}"
PORT="${4:-5201}"

: >"$OUT_FILE"

# -t tcp  -i info  -n numeric  -o timers  -e extended  -m memory
# -H no-header  -O one-line-per-socket (critical for line-based parsing)
FILTER="dst ${PEER} and dport = ${PORT}"

while true; do
	ts=$(date +%s.%N)
	while IFS= read -r line; do
		[ -n "$line" ] && printf '%s\t%s\n' "$ts" "$line"
	done < <(ss -tinoemHO "$FILTER" 2>/dev/null) >>"$OUT_FILE"
	sleep "$INTERVAL"
done
