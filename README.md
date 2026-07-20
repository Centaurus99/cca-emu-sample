# CCA over rattan (iperf3 experiment)

A small, self-contained sample experiment that runs an **iperf3** bulk transfer
over a **rattan**-emulated network under a chosen congestion-control algorithm
(the `CCA` variable, default **BBR**), and records the sender's TCP/CCA state
over time: in-flight, cwnd, pacing/delivery rate, per-packet RTT, retransmits,
and, under BBR, its bw estimate and pacing/cwnd gains.

## Target network

| property            | value                                         |
| ------------------- | --------------------------------------------- |
| RTT                 | 40 ms (20 ms up + 20 ms down, static)         |
| downlink bandwidth  | **10 → 20 → 10 Mbps**, 20 s per phase, then holds 10 Mbps |
| uplink (ACK path)   | 100 Mbps, lossless                            |
| bottleneck buffer   | 1 MB DropTail (~10×BDP@20Mbps, deep)          |
| loss                | none                                          |

The data flows **right → left** (client → server); the shaped downlink is the
`down_*` chain in `rattan.toml`. The schedule is driven by
`traces/bw_trace.json` (validate it with
`rattan run -c rattan.toml --visualize-trace 65s --visualize-trace-mode csv`).

## Layout

```
cca-emu-sample/
├── run.sh              # entry point: runs one experiment (needs root)
├── rattan.toml         # topology: 40ms RTT, 10/20/10 Mbps downlink
├── traces/bw_trace.json# the 20/20/20 s bandwidth schedule
├── bin/
│   ├── server.sh       # LEFT ns: iperf3 -s
│   ├── client.sh       # RIGHT ns: tcpdump + ss monitor + iperf3 -c $CCA
│   └── monitor_ss.sh   # ~100 Hz `ss -ti` sampler of the sender socket
├── kern-mod/           # optional: out-of-tree `kern_bbr` module (modified BBR)
├── analyze.py          # parse -> CSVs + plots + summary (uv script)
└── results/            # created per run: run-<timestamp>/ (+ 'latest' symlink)
```

## Requirements

rattan builds network namespaces and tcpdump captures packets, so it needs the
`cap_net_admin` / `cap_sys_admin` privileges: either run as **root**, or use a
`rattan` binary that carries file capabilities (`getcap $(which rattan)` shows
`cap_net_admin,cap_sys_admin,...+ep`), in which case **no sudo is needed**. Do
**not** wrap `run.sh` in `unshare -r`: entering an unprivileged user namespace
drops those file capabilities and netns creation fails with `Permission denied`.

- `rattan` (in PATH), `iperf3`, `tcpdump`, `ss` (iproute2)
- a kernel exposing the chosen CCA (check
  `sysctl net.ipv4.tcp_available_congestion_control`; `modprobe tcp_bbr` for the
  default `bbr`, or build the bundled `kern_bbr`, see `kern-mod/`)
- `tshark`: optional, only for per-packet RTT from the capture
- `uv`: for `analyze.py` (fetches pandas / numpy / matplotlib on first run)

## Run

```bash
./run.sh                           # 55 s, BBR (default), ~100 Hz sampling
DURATION=60 CCA=cubic INTERVAL=0.01 ./run.sh  # override duration / CCA / sampling
./run.sh /path/to/out_dir          # custom output directory
# prefix with `sudo` only if your rattan binary lacks file capabilities
```

Then analyse:

```bash
uv run analyze.py results/latest
```

### Zoom into a time window

Pass `--start` / `--end` (seconds) to redraw the four plots focused on a span,
with the y-axis auto-scaled to what's visible. Focused plots are written as
`plots/<name>_<t0>-<t1>s.png` and never overwrite the full-run views; the CSVs
and `summary.txt` are left untouched.

```bash
uv run analyze.py results/latest --start 18 --end 22   # 10->20 Mbps ramp (20 s)
uv run analyze.py results/latest --start 38 --end 43   # 20->10 Mbps drop (40 s)
uv run analyze.py results/latest --start 0  --end 3    # STARTUP
uv run analyze.py results/latest --start 40            # 40 s -> end of run
```

## Example results

`results/example-bbr/` and `results/example-kern_bbr/` are committed sample
runs (60 s each): their `plots/` and `summary.txt` show the output without
running anything (the raw captures and logs under `data/` and `logs/` are not
committed). Compare `plots/throughput_19-22s.png` (the 10->20 Mbps ramp): stock
`bbr` reaches the new rate in one smooth probe, while `kern_bbr` climbs to it as
a per-RTT staircase, which is the whole point of the `kern_bbr` patch (see
`kern-mod/`).

## Outputs (per run, under `results/run-<ts>/`)

| file                         | contents                                            |
| ---------------------------- | --------------------------------------------------- |
| `data/ss.log`                | raw `ss -ti` samples (`<ts>\t<line>`), re-parseable  |
| `data/ss_timeseries.csv`     | every TCP/CCA field vs time (see below)             |
| `data/client.pcap`           | sender header capture (per-packet RTT source)       |
| `data/per_packet_rtt.csv`    | per-segment RTT from the capture (needs tshark)     |
| `data/packet.flow`           | rattan per-flow packet index                        |
| `data/packet.rtl`            | rattan per-packet cell-info log                     |
| `data/goodput.csv`           | true goodput, d(bytes_acked)/dt binned to 1 s       |
| `logs/iperf3-client.json`    | full iperf3 JSON (totals; intervals unreliable)     |
| `logs/rattan.log`            | rattan engine log                                   |
| `link_schedule.csv`          | the emulated capacity schedule (ground truth)       |
| `plots/throughput.png`       | delivery/pacing/bbr-bw vs link capacity             |
| `plots/inflight.png`         | in-flight & cwnd vs 1×/2× BDP                       |
| `plots/rtt.png`              | per-packet RTT + srtt + minrtt                      |
| `plots/gains.png`            | pacing_gain / cwnd_gain (BBR only)                  |
| `plots/*_<t0>-<t1>s.png`     | focused views (only when `--start/--end` are given) |
| `summary.txt`                | per-phase digest                                    |

### Recorded TCP/CCA fields (`ss_timeseries.csv`)

`t`, `cwnd_pkts`, `cwnd_bytes`, `unacked_pkts`, **`inflight_bytes`**,
`ssthresh`, `lost`, `sacked`, `retrans_now`, `retrans_total`, `bytes_sent`,
`bytes_acked`, `bytes_retrans`, `data_segs_out`, `srtt_ms`, `rttvar_ms`,
`minrtt_ms`, **`pacing_rate_bps`**, **`delivery_rate_bps`**, `send_bps`,
**`bbr_bw_bps`**, `bbr_mrtt_ms`, **`pacing_gain`**, **`cwnd_gain`**,
`app_limited`, `mss`.

The `bbr_*` / `pacing_gain` / `cwnd_gain` columns come from ss's `bbr:(...)`
field and are only populated when `CCA=bbr`; other algorithms leave them empty.

## Notes

- **Congestion control** is selected with `CCA=` (a name from
  `tcp_available_congestion_control`); the default is `bbr`. The BBR-internal
  plots (`gains.png`, the bbr-bw line) only carry data under BBR.
- **BBR phase** (STARTUP / DRAIN / PROBE_BW / PROBE_RTT) is not exported by
  `ss`; it is inferred from `pacing_gain` / `cwnd_gain` in `plots/gains.png`
  (STARTUP ≈ 2.89; PROBE_BW cycles 1.25 / 0.75 / 1×; PROBE_RTT drops cwnd to 4).
  For the true phase, attach `bpftrace`/`tcp_bbr` tracepoints in `client.sh`.
- **Per-packet RTT** = `tcp.analysis.ack_rtt` measured at the sender capture
  (segment departure → its ACK). `srtt`/`minrtt` come from the kernel via `ss`.
  **t=0 is the first captured packet** (pcap `frame.time_epoch` of frame 1). Both
  series are zeroed to it on the **same wall clock** (the pcap uses each ACK's
  absolute `frame.time_epoch`, the ss log its `date +%s.%N` stamp, both
  `CLOCK_REALTIME`), so the scatter overlays srtt. (Using tshark's relative
  `frame.time_relative` per stream would instead shift per-packet RTT ~150 ms
  late.) Note `srtt` is an EWMA (gain 1/8): it is a *smoothed* trace through the
  per-packet cloud and lags sharp RTT edges by design.
- **Goodput** in `goodput.csv` is `d(bytes_acked)/dt` (1 s bins) from `ss`, and
  the throughput plot shows only kernel/CCA rates. iperf3's own sub-second
  interval goodput is **not** used: the sender writes to its socket in bursts as
  the buffer drains, so those windows swing between 0 and >4× the link rate
  (~440/600 zeros). iperf3's end-of-run totals (in the summary) are still valid.
- The bottleneck buffer (`byte_limit` in `rattan.toml`) is a deep ~10×BDP@20Mbps
  (1 MB), so with BBR its own in-flight cap (not tail drops) governs the queue;
  a loss-based CCA (e.g. `cubic`) would instead fill it and bloat RTT. Lower it to
  study behaviour under shallow buffers.
- Change RTT via the two `Delay` cells; change the bandwidth schedule by editing
  `traces/bw_trace.json` (durations in ns, rates in bps).
```
