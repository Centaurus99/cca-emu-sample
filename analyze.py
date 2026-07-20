#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pandas", "numpy", "matplotlib"]
# ///
"""Parse a CCA-over-rattan run into tidy CSVs, plots, and a summary.

The bbr_*/gain columns and their plots only populate when CCA=bbr (they come
from ss's `bbr:(...)` field); other algorithms leave them empty.

Inputs (produced by run.sh, under OUT_DIR):
  data/ss.log              raw high-frequency `ss -ti` samples of the sender
  data/client.pcap         sender-side header capture (per-packet RTT via tshark)
  logs/iperf3-client.json  iperf3 JSON (goodput per 0.1 s interval)
  link_schedule.csv        the emulated downlink capacity schedule

Outputs (under OUT_DIR):
  data/ss_timeseries.csv     every BBR/TCP field over time
  data/per_packet_rtt.csv    per-segment RTT from the capture (if tshark present)
  data/goodput.csv           true goodput series, d(bytes_acked)/dt binned to 1 s
  plots/*.png                throughput / inflight / rtt / gains
  summary.txt                per-phase digest

Usage:
  uv run analyze.py [OUT_DIR]                 full run (CSVs + plots + summary)
  uv run analyze.py [OUT_DIR] --start 38 --end 46   focused plots for 38-46 s
  uv run analyze.py [OUT_DIR] --start 40            40 s -> end of run
OUT_DIR defaults to results/latest. A focus window only (re)draws the plots,
saved as plots/*_<t0>-<t1>s.png; it leaves the full-run CSVs/summary untouched.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

BASE_RTT_S = 0.040  # target min RTT (up_delay 20ms + down_delay 20ms)
PORT = 5201

_UNIT = {"": 1.0, "k": 1e3, "m": 1e6, "g": 1e9, "t": 1e12}


def _rate(text: str, key: str) -> float | None:
    """Parse a bits/sec field like 'pacing_rate 69458720448bps' or '9.8Mbps'."""
    m = re.search(rf"{key}[:\s]+([0-9.]+)([kKmMgGtT]?)(?:bps|bit)", text)
    if not m:
        return None
    return float(m.group(1)) * _UNIT[m.group(2).lower()]


def _int(text: str, key: str) -> int | None:
    m = re.search(rf"\b{key}:(\d+)", text)
    return int(m.group(1)) if m else None


def parse_ss_log(path: Path) -> pd.DataFrame:
    """Turn raw ss samples into a per-sample DataFrame for the data socket."""
    rows: list[dict] = []
    for raw in path.read_text().splitlines():
        if "\t" not in raw:
            continue
        ts_str, line = raw.split("\t", 1)
        if "cwnd:" not in line:  # skip pre-handshake / empty lines
            continue
        try:
            ts = float(ts_str)
        except ValueError:
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        local, peer = parts[3], parts[4]

        bbr = re.search(
            r"bbr:\(bw:([0-9.]+)([kKmMgGtT]?)(?:bps|bit),mrtt:([0-9.]+),"
            r"pacing_gain:([0-9.]+),cwnd_gain:([0-9.]+)\)",
            line,
        )
        rtt = re.search(r"\brtt:([0-9.]+)/([0-9.]+)", line)
        retr = re.search(r"\bretrans:(\d+)/(\d+)", line)
        minrtt = re.search(r"\bminrtt:([0-9.]+)", line)

        mss = _int(line, "mss")
        cwnd = _int(line, "cwnd")
        unacked = _int(line, "unacked") or 0

        rows.append(
            {
                "ts": ts,
                "sock": f"{local}->{peer}",
                "mss": mss,
                "cwnd_pkts": cwnd,
                "cwnd_bytes": (cwnd or 0) * (mss or 0),
                "unacked_pkts": unacked,
                "inflight_bytes": unacked * (mss or 0),
                "ssthresh": _int(line, "ssthresh"),
                "lost": _int(line, "lost") or 0,
                "sacked": _int(line, "sacked") or 0,
                "retrans_now": int(retr.group(1)) if retr else 0,
                "retrans_total": int(retr.group(2)) if retr else 0,
                "bytes_sent": _int(line, "bytes_sent"),
                "bytes_acked": _int(line, "bytes_acked"),
                "bytes_retrans": _int(line, "bytes_retrans") or 0,
                "data_segs_out": _int(line, "data_segs_out") or 0,
                "srtt_ms": float(rtt.group(1)) if rtt else None,
                "rttvar_ms": float(rtt.group(2)) if rtt else None,
                "minrtt_ms": float(minrtt.group(1)) if minrtt else None,
                "pacing_rate_bps": _rate(line, "pacing_rate"),
                "delivery_rate_bps": _rate(line, "delivery_rate"),
                "send_bps": _rate(line, "send"),
                "bbr_bw_bps": float(bbr.group(1)) * _UNIT[bbr.group(2).lower()]
                if bbr
                else None,
                "bbr_mrtt_ms": float(bbr.group(3)) if bbr else None,
                "pacing_gain": float(bbr.group(4)) if bbr else None,
                "cwnd_gain": float(bbr.group(5)) if bbr else None,
                "app_limited": "app_limited" in line,
            }
        )

    df = pd.DataFrame(rows)
    if df.empty:
        return df
    # Keep the bulk data socket (most segments sent), drop the idle control conn.
    top = df.groupby("sock")["data_segs_out"].max().idxmax()
    df = df[df["sock"] == top].copy()
    df["t"] = df["ts"] - df["ts"].min()
    return df.sort_values("t").reset_index(drop=True)


def parse_link_schedule(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    df = pd.read_csv(path)
    col = "down_bandwidth_bandwidth"
    if col not in df.columns:
        return None

    def to_mbps(s: str) -> float:
        m = re.match(r"([0-9.]+)([kKmMgG]?)", str(s))
        return float(m.group(1)) * _UNIT[m.group(2).lower()] / 1e6 if m else np.nan

    df["cap_mbps"] = df[col].map(to_mbps)
    df["start"] = df["start_time_secs"].astype(float)
    df["end"] = df["start"] + df["duration_secs"].astype(float)
    return df[["start", "end", "cap_mbps"]].reset_index(drop=True)


def parse_iperf(path: Path) -> dict:
    """iperf3 end-of-run totals only.

    The per-0.1 s *interval* goodput is deliberately ignored: the sender's
    socket buffer drains in bursts, so iperf reports a full buffer's worth of
    bytes in some windows and 0 in most others (~440/600 zeros here). That is a
    write-batching artifact, not on-wire throughput. The `end` totals are fine;
    for a time series use `goodput_from_ss` (bytes_acked) instead.
    """
    if not path.exists():
        return {}
    try:
        j = json.loads(path.read_text())
    except (json.JSONDecodeError, ValueError):
        return {}
    end = j.get("end", {})
    return {
        "sent_mbps": end.get("sum_sent", {}).get("bits_per_second", 0) / 1e6,
        "recv_mbps": end.get("sum_received", {}).get("bits_per_second", 0) / 1e6,
        "retransmits": end.get("sum_sent", {}).get("retransmits"),
    }


def goodput_from_ss(ss, bin_s: float = 1.0) -> pd.DataFrame:
    """True goodput time series = d(bytes_acked)/dt, binned to `bin_s` seconds.

    bytes_acked is cumulative ACKed application data, so its slope is the real
    delivered throughput, smooth and free of the sender-side write bursts that
    make iperf's sub-second intervals oscillate between 0 and >4x the link rate.
    """
    if ss.empty or "bytes_acked" not in ss or ss["bytes_acked"].isna().all():
        return pd.DataFrame()
    d = ss.dropna(subset=["bytes_acked"]).copy()
    d["bin"] = (d["t"] // bin_s).astype(int)
    g = (
        d.groupby("bin")
        .agg(
            t=("t", "last"),
            acked=("bytes_acked", "last"),
            retr=("retrans_total", "last"),
        )
        .reset_index(drop=True)
    )
    g["goodput_mbps"] = g["acked"].diff() * 8 / g["t"].diff() / 1e6
    g["retransmits"] = g["retr"].diff()
    return g.dropna(subset=["goodput_mbps"])[["t", "goodput_mbps", "retransmits"]]


def parse_per_packet_rtt(pcap: Path) -> pd.DataFrame:
    """Per-segment RTT from the sender capture via tshark (optional).

    Emits `ts_abs` (absolute Unix epoch of the ACK) so it shares the same
    wall clock as the `ss` samples; `main` zeroes both to a common origin.
    Using tshark's `frame.time_relative` instead would offset the series by
    the gap between the pcap's first packet (iperf3's control SYN) and the
    data connection, making per-packet RTT look ~150 ms late vs. srtt.
    """
    if not pcap.exists() or shutil.which("tshark") is None:
        return pd.DataFrame()
    try:
        out = subprocess.run(
            [
                "tshark",
                "-r",
                str(pcap),
                "-Y",
                f"tcp.analysis.ack_rtt && tcp.srcport=={PORT}",
                "-T",
                "fields",
                "-e",
                "frame.time_epoch",
                "-e",
                "tcp.analysis.ack_rtt",
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return pd.DataFrame()
    rows = []
    for ln in out.splitlines():
        f = ln.split("\t")
        if len(f) == 2 and f[0] and f[1]:
            try:
                rows.append({"ts_abs": float(f[0]), "rtt_ms": float(f[1]) * 1e3})
            except ValueError:
                continue
    return pd.DataFrame(rows)


def pcap_start_epoch(pcap: Path) -> float | None:
    """Absolute epoch of the first captured packet; the t=0 reference."""
    if not pcap.exists() or shutil.which("tshark") is None:
        return None
    try:
        out = subprocess.run(
            [
                "tshark",
                "-r",
                str(pcap),
                "-c",
                "1",
                "-T",
                "fields",
                "-e",
                "frame.time_epoch",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout.strip()
        return float(out) if out else None
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def _win(df, window):
    """Restrict a DataFrame with a `t` column to the [t0, t1] window."""
    if window is None or df is None or df.empty:
        return df
    t0, t1 = window
    return df[(df.t >= t0) & (df.t <= t1)]


def _clip_seg(start, end, window):
    """Clip a [start, end] segment to the window; None if it falls outside."""
    if window is None:
        return start, end
    s, e = max(start, window[0]), min(end, window[1])
    return (s, e) if e > s else None


def _cap_steps(sched, ax, window):
    if sched is None:
        return
    labeled = False
    for _, r in sched.iterrows():
        seg = _clip_seg(r.start, r.end, window)
        if seg is None:
            continue
        ax.plot(
            list(seg),
            [r.cap_mbps, r.cap_mbps],
            color="black",
            lw=1.4,
            ls="--",
            alpha=0.7,
            label=None if labeled else "link capacity",
        )
        labeled = True


def _finish(fig, ax, pdir, name, suffix, window):
    if window is not None:
        ax.set_xlim(*window)
    ax.legend(loc="upper right", fontsize=8)
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(str(pdir / f"{name}{suffix}.png"), dpi=130)
    plt.close(fig)


def make_plots(out: Path, ss, ppr, sched, window=None):
    """Render the four plots; when `window` is set, focus on that time span.

    Data is filtered to the window so the y-axis auto-scales to the visible
    range, and focused plots are saved with a `_<t0>-<t1>s` filename suffix so
    they never overwrite the full-run views.
    """
    pdir = out / "plots"
    pdir.mkdir(exist_ok=True)
    suffix = "" if window is None else f"_{window[0]:g}-{window[1]:g}s"
    ssw, pprw = _win(ss, window), _win(ppr, window)

    # 1) throughput vs link capacity (kernel/BBR rates only; iperf's sender-side
    #    sub-second goodput is a write-batching artifact, so it is not plotted)
    fig, ax = plt.subplots(figsize=(11, 4.2))
    if not ssw.empty:
        ax.plot(ssw.t, ssw.delivery_rate_bps / 1e6, lw=1, label="delivery_rate")
        ax.plot(ssw.t, ssw.bbr_bw_bps / 1e6, lw=1, label="bbr bw estimate")
        ax.plot(
            ssw.t, ssw.pacing_rate_bps / 1e6, lw=0.8, alpha=0.6, label="pacing_rate"
        )
    _cap_steps(sched, ax, window)
    ax.set(xlabel="time (s)", ylabel="Mbps", title="BBR throughput vs link capacity")
    _finish(fig, ax, pdir, "throughput", suffix, window)

    # 2) inflight & cwnd vs BDP
    fig, ax = plt.subplots(figsize=(11, 4.2))
    if not ssw.empty:
        ax.plot(ssw.t, ssw.inflight_bytes / 1e3, lw=1, label="inflight (unacked*mss)")
        ax.plot(ssw.t, ssw.cwnd_bytes / 1e3, lw=1, alpha=0.7, label="cwnd")
    if sched is not None:
        labeled = False
        for _, r in sched.iterrows():
            seg = _clip_seg(r.start, r.end, window)
            if seg is None:
                continue
            bdp = r.cap_mbps * 1e6 * BASE_RTT_S / 8 / 1e3
            ax.plot(
                list(seg),
                [bdp, bdp],
                color="green",
                ls="--",
                lw=1.2,
                alpha=0.7,
                label=None if labeled else "1x BDP",
            )
            ax.plot(
                list(seg),
                [2 * bdp, 2 * bdp],
                color="red",
                ls=":",
                lw=1.2,
                alpha=0.7,
                label=None if labeled else "2x BDP",
            )
            labeled = True
    ax.set(xlabel="time (s)", ylabel="KB", title="In-flight & cwnd vs BDP")
    _finish(fig, ax, pdir, "inflight", suffix, window)

    # 3) RTT
    fig, ax = plt.subplots(figsize=(11, 4.2))
    if not pprw.empty:
        ax.scatter(
            pprw.t,
            pprw.rtt_ms,
            s=3,
            alpha=0.25,
            color="grey",
            label="per-packet RTT (pcap)",
        )
    if not ssw.empty:
        ax.plot(ssw.t, ssw.srtt_ms, lw=1, color="C0", label="srtt (ss)")
        ax.plot(ssw.t, ssw.minrtt_ms, lw=1, color="C3", label="minrtt (ss)")
    ax.axhline(
        BASE_RTT_S * 1e3, color="black", ls="--", lw=1, alpha=0.6, label="base RTT 40ms"
    )
    ax.set(xlabel="time (s)", ylabel="RTT (ms)", title="Round-trip time")
    _finish(fig, ax, pdir, "rtt", suffix, window)

    # 4) BBR gains (phase proxy)
    if not ssw.empty:
        fig, ax = plt.subplots(figsize=(11, 3.4))
        ax.step(ssw.t, ssw.pacing_gain, where="post", lw=1, label="pacing_gain")
        ax.step(ssw.t, ssw.cwnd_gain, where="post", lw=1, label="cwnd_gain")
        ax.set(
            xlabel="time (s)",
            ylabel="gain",
            title="BBR pacing/cwnd gain (STARTUP~2.9, ProbeBW~1.25/0.75/1)",
        )
        _finish(fig, ax, pdir, "gains", suffix, window)


def _phases_from_sched(sched, t_end):
    """Derive per-phase [start, end, cap] spans from the link schedule.

    Consecutive same-capacity segments are merged (so the trailing hold folds
    into the final phase), and everything is clipped to the run's data end.
    """
    phases: list[list] = []
    for _, r in sched.iterrows():
        if r.start >= t_end:
            break
        end = min(r.end, t_end)
        cap = f"{r.cap_mbps:g}Mbps"
        if phases and phases[-1][2] == cap and abs(phases[-1][1] - r.start) < 1e-6:
            phases[-1][1] = end
        else:
            phases.append([r.start, end, cap])
    return [tuple(p) for p in phases]


def write_summary(out: Path, ss, iperf_sum, ppr, sched):
    lines = ["=== CCA over rattan run summary ===", ""]
    if iperf_sum:
        lines += [
            f"iperf3 sent     : {iperf_sum.get('sent_mbps', 0):.3f} Mbps",
            f"iperf3 received : {iperf_sum.get('recv_mbps', 0):.3f} Mbps",
            f"iperf3 retrans  : {iperf_sum.get('retransmits')}",
            "",
        ]
    if not ss.empty:
        lines.append("per-phase (from ss samples):")
        phases = (
            _phases_from_sched(sched, ss.t.max())
            if sched is not None
            else [(ss.t.min(), ss.t.max(), "all")]
        )
        hdr = (
            f"  {'phase':<18}{'goodput':>10}{'inflight_KB':>13}"
            f"{'srtt_ms':>9}{'minrtt':>8}{'retrans':>9}"
        )
        lines.append(hdr)
        for a, b, cap in phases:
            seg = ss[(ss.t >= a) & (ss.t < b)]
            if seg.empty:
                continue
            lines.append(
                f"  {f'{a:g}-{b:g}s @{cap}':<18}"
                f"{seg.delivery_rate_bps.mean() / 1e6:>9.2f}M"
                f"{seg.inflight_bytes.mean() / 1e3:>13.1f}"
                f"{seg.srtt_ms.mean():>9.1f}"
                f"{seg.minrtt_ms.min():>8.1f}"
                f"{int(seg.retrans_total.max() - seg.retrans_total.min()):>9}"
            )
        lines += [
            "",
            f"overall min srtt : {ss.srtt_ms.min():.1f} ms",
            f"overall max srtt : {ss.srtt_ms.max():.1f} ms",
            f"total retrans    : {int(ss.retrans_total.max())} segments",
            f"max inflight     : {ss.inflight_bytes.max() / 1e3:.1f} KB",
            f"ss samples       : {len(ss)}",
        ]
    if not ppr.empty:
        lines += [
            "",
            f"per-packet RTT   : n={len(ppr)}, "
            f"min={ppr.rtt_ms.min():.1f} p50={ppr.rtt_ms.median():.1f} "
            f"p95={ppr.rtt_ms.quantile(0.95):.1f} max={ppr.rtt_ms.max():.1f} ms",
        ]
    text = "\n".join(lines) + "\n"
    (out / "summary.txt").write_text(text)
    print(text)


def main() -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(
        description="Analyze a CCA-over-rattan run; optionally focus on a window."
    )
    ap.add_argument(
        "out_dir",
        nargs="?",
        default=str(here / "results" / "latest"),
        help="run directory (default: results/latest)",
    )
    ap.add_argument("--start", type=float, help="focus window start (s)")
    ap.add_argument("--end", type=float, help="focus window end (s)")
    args = ap.parse_args()

    out = Path(args.out_dir).resolve()
    if not out.exists():
        print(f"error: {out} not found. Run ./run.sh first.", file=sys.stderr)
        return 1
    print(f"[analyze] {out}")

    ss = parse_ss_log(out / "data" / "ss.log")
    iperf_sum = parse_iperf(out / "logs" / "iperf3-client.json")
    ppr = parse_per_packet_rtt(out / "data" / "client.pcap")
    sched = parse_link_schedule(out / "link_schedule.csv")

    # t=0 reference = the first captured packet. Both the ss log (`date +%s.%N`)
    # and the pcap (`frame.time_epoch`) are on the same CLOCK_REALTIME wall clock,
    # so zeroing both to this origin puts srtt and per-packet RTT on one timeline.
    origin = pcap_start_epoch(out / "data" / "client.pcap")
    if origin is None:  # no pcap/tshark: fall back to the first ss sample
        origin = ss["ts"].min() if not ss.empty else None
    if origin is None and not ppr.empty:
        origin = ppr["ts_abs"].min()
    if origin is not None:
        if not ss.empty:
            ss["t"] = ss["ts"] - origin
        if not ppr.empty:
            ppr = ppr.copy()
            ppr["t"] = ppr["ts_abs"] - origin

    # Resolve the optional focus window; a missing bound extends to the data edge.
    window = None
    if args.start is not None or args.end is not None:
        ends = [d.t.max() for d in (ss, ppr) if d is not None and not d.empty]
        data_end = max(ends) if ends else 0.0
        window = (args.start or 0.0, args.end if args.end is not None else data_end)

    if window is None:
        if not ss.empty:
            ss.to_csv(out / "data" / "ss_timeseries.csv", index=False)
        good = goodput_from_ss(ss)
        if not good.empty:
            good.to_csv(out / "data" / "goodput.csv", index=False)
        if not ppr.empty:
            ppr.to_csv(out / "data" / "per_packet_rtt.csv", index=False)
        make_plots(out, ss, ppr, sched)
        write_summary(out, ss, iperf_sum, ppr, sched)
        print(f"[analyze] wrote CSVs, plots/ and summary.txt under {out}")
    else:
        make_plots(out, ss, ppr, sched, window=window)
        print(
            f"[analyze] wrote focused plots plots/*_{window[0]:g}-{window[1]:g}s.png "
            f"for t in [{window[0]:g}, {window[1]:g}] s"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
