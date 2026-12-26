#!/usr/bin/env python3
"""
eval_amc_throughput.py — AMC throughput / reliability evaluation for the
randomized swap-policy capture (none / WRF / WUF / GGM).

Joins per-TB DL HARQ feedback (dl_harq.jsonl) to the active swap policy
(swap_metrics.jsonl) by wall-clock time, trims an OLLA warm-up window at the
start of every policy block, drops reconnection fragments, auto-identifies the
weak user, and reports per-user, per-policy:

    * delivered DL goodput (Mbps) = sum(tbs where ack) / active_time
    * first-transmission BLER (%) = NACK / (ACK + NACK), DTX excluded
    * mean first-tx MCS
    * N transport blocks

Plus full-buffer verification (buffer_bytes over time) and OLLA convergence
(mean MCS vs seconds-into-block). Figures: *_goodput/_bler/_mcs/_olla/_buffer.png

Usage
-----
    python3 eval_amc_throughput.py --swap SWAP.jsonl --dlharq DL.jsonl \
        [--warmup auto] [--out-prefix PREFIX] [--min-frac 0.02]

--warmup : seconds trimmed from each policy block. "auto" (default) uses
           20% of the median block length, capped at 5 s, so it works for both
           short (smoke) and long (production) blocks. A number forces that value.
--min-frac : users with fewer than this fraction of the busiest user's TBs are
           treated as reconnection fragments and dropped (default 0.02).
"""

import argparse
import bisect
import json
import sys
from collections import defaultdict

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

plt.rcParams.update({
    "figure.dpi": 150, "savefig.dpi": 150, "savefig.bbox": "tight",
    "font.size": 10, "axes.titlesize": 11, "axes.labelsize": 10,
    "legend.fontsize": 9, "xtick.labelsize": 9, "ytick.labelsize": 9,
    "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "grid.alpha": 0.3, "grid.linewidth": 0.6,
})

POLICY_ORDER = ["none", "wrf", "wuf", "ggm"]
POLICY_LABEL = {"none": "No-swap", "wrf": "WRF", "wuf": "WUF", "ggm": "GGM"}
POLICY_COLOR = {"none": "#8c8c8c", "wrf": "#1f77b4", "wuf": "#2ca02c", "ggm": "#d62728"}


def load_jsonl(path):
    rows, bad = [], 0
    with open(path) as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                rows.append(json.loads(ln))
            except json.JSONDecodeError:
                bad += 1
    return rows, bad


def build_timeline(swap_rows):
    rows = sorted((r for r in swap_rows if "t" in r and "policy" in r),
                  key=lambda r: r["t"])
    if not rows:
        sys.exit("ERROR: swap_metrics has no rows with both 't' and 'policy'.")
    times = [r["t"] for r in rows]
    pols = [r["policy"] for r in rows]
    blocks = []
    start, cur = times[0], pols[0]
    for i in range(1, len(rows)):
        if pols[i] != cur:
            blocks.append((cur, start, times[i]))
            cur, start = pols[i], times[i]
    blocks.append((cur, start, times[-1]))
    return times, pols, blocks


def policy_at(t, times, pols):
    i = bisect.bisect_right(times, t) - 1
    return pols[i] if i >= 0 else None


def block_start_at(t, blocks):
    for pol, t0, t1 in blocks:
        if t0 <= t < t1:
            return t0
    pol, t0, t1 = blocks[-1]
    return t0 if t >= t0 else None


def active_time_per_policy(blocks, warmup_ms):
    out = defaultdict(float)
    for pol, t0, t1 in blocks:
        out[pol] += max(0.0, (t1 - t0) - warmup_ms) / 1000.0
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--swap", required=True)
    ap.add_argument("--dlharq", required=True)
    ap.add_argument("--warmup", default="auto",
                    help='seconds trimmed per block, or "auto" (default)')
    ap.add_argument("--out-prefix", default="amc_eval")
    ap.add_argument("--sessions", default=None,
                    help="ue_sessions.json from the flow (rnti->user grouping; folds reconnections). "
                         "If given, used instead of the built-in RNTI heuristic.")
    ap.add_argument("--min-frac", type=float, default=0.02,
                    help="(heuristic only) drop users below this fraction of the busiest user's TBs")
    ap.add_argument("--reconnect-guard", type=float, default=2.0,
                    help="seconds trimmed around each RNTI attach/detach (reconnect transient); 0=off")
    ap.add_argument("--outage-threshold", type=float, default=0.4,
                    help="target rate (Mbps) for goodput outage = P(1s goodput < this)")
    args = ap.parse_args()

    swap_rows, swbad = load_jsonl(args.swap)
    dl_rows, dlbad = load_jsonl(args.dlharq)
    if not dl_rows:
        sys.exit("ERROR: dl_harq.jsonl empty.")
    if swbad or dlbad:
        print(f"(skipped malformed lines: swap={swbad}, dl={dlbad})")

    times, pols, blocks = build_timeline(swap_rows)

    # ---- warm-up: auto = 20% of median block, cap 5 s ----
    blk_durs = sorted((t1 - t0) / 1000.0 for _, t0, t1 in blocks)
    med_blk = blk_durs[len(blk_durs) // 2] if blk_durs else 0.0
    if str(args.warmup).lower() == "auto":
        warmup_s = min(0.2 * med_blk, 5.0)
    else:
        warmup_s = float(args.warmup)
    warmup_ms = warmup_s * 1000.0

    # ---- rnti -> user grouping ----
    # Preferred: the flow's ue_sessions.json (folds reconnections by IMSI/TMSI).
    # Fallback: built-in heuristic (sorted RNTI, drop small fragments).
    have_mcs = any("mcs" in r for r in dl_rows)
    umap = {}          # rnti -> user label (u0..uN)
    user_name = {}     # label -> display name (IMSI/TMSI key, or the RNTI)
    dropped = {}

    if args.sessions:
        d = json.load(open(args.sessions))
        users_obj = d.get("users", d) if isinstance(d, dict) else d

        def _to_rnti(v):
            if isinstance(v, int):
                return v
            if isinstance(v, str):
                try:
                    return int(v, 16) if v.lower().startswith("0x") else int(v)
                except ValueError:
                    return None
            return None

        def _rntis(obj):
            out = []
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k == "rnti":
                        rn = _to_rnti(v)
                        if rn is not None:
                            out.append(rn)
                    else:
                        out += _rntis(v)
            elif isinstance(obj, list):
                for v in obj:
                    out += _rntis(v)
            return out

        for i, uk in enumerate(sorted(users_obj.keys())):
            lab = f"u{i}"; user_name[lab] = str(uk)
            for rn in _rntis(users_obj[uk]):
                umap[rn] = lab
        users = sorted(set(umap.values()), key=lambda s: int(s[1:]))
        print(f"grouping: ue_sessions.json ({len(users)} users, "
              f"{len(umap)} RNTIs folded)")
    else:
        ntb_total = defaultdict(int)
        for r in dl_rows:
            if "rnti" in r:
                ntb_total[r["rnti"]] += 1
        nmax = max(ntb_total.values()) if ntb_total else 0
        keep = sorted(r for r, n in ntb_total.items()
                      if n >= args.min_frac * nmax and n >= 50)
        umap = {r: f"u{i}" for i, r in enumerate(keep)}
        user_name = {f"u{i}": str(r) for i, r in enumerate(keep)}
        users = [umap[r] for r in keep]
        dropped = {r: ntb_total[r] for r in sorted(set(ntb_total) - set(keep))}
        print("grouping: built-in RNTI heuristic (no --sessions given)")

    span = (times[-1] - times[0]) / 1000.0
    bpol = defaultdict(int)
    for p, _, _ in blocks:
        bpol[p] += 1
    print(f"\nSpan {span:.1f}s | {len(blocks)} blocks | median block {med_blk:.1f}s "
          f"| warm-up {warmup_s:.1f}s/block")
    print("blocks/policy:", {POLICY_LABEL.get(k, k): v for k, v in bpol.items()})
    print("users:", {u: user_name[u] for u in users})
    if dropped:
        print(f"dropped as reconnect fragments (RNTI:N): {dropped}")

    active_s = active_time_per_policy(blocks, warmup_ms)

    # ---- reconnect guard: trim a window around each RNTI's attach/detach ----
    # A kept RNTI whose first TB is well after capture start = a (re)attach; whose
    # last TB is well before capture end = a drop. Trim +/- guard around those
    # moments, so the drop->gap->reattach transient (NACK bursts, OLLA re-converge)
    # doesn't contaminate per-policy stats. Data-driven -> works with or without sessions.
    guard_ms = args.reconnect_guard * 1000.0
    bad_iv = []
    if guard_ms > 0:
        rfirst, rlast = {}, {}
        for r in dl_rows:
            t = r.get("t"); rn = r.get("rnti")
            if t is None or rn not in umap:
                continue
            if rn not in rfirst or t < rfirst[rn]: rfirst[rn] = t
            if rn not in rlast or t > rlast[rn]:   rlast[rn] = t
        if rfirst:
            g0, g1 = min(rfirst.values()), max(rlast.values())
            for rn in umap:
                if rn in rfirst and rfirst[rn] > g0 + guard_ms:
                    bad_iv.append((rfirst[rn] - guard_ms, rfirst[rn] + guard_ms))
                if rn in rlast and rlast[rn] < g1 - guard_ms:
                    bad_iv.append((rlast[rn] - guard_ms, rlast[rn] + guard_ms))
            bad_iv.sort()
        print(f"reconnect guard: {args.reconnect_guard:.1f}s, {len(bad_iv)} transient window(s)")

    def in_guard(t):
        for a, b in bad_iv:
            if a <= t <= b:
                return True
            if a > t:
                break
        return False

    deliv_bits = defaultdict(float)
    ftx_ack = defaultdict(int); ftx_nack = defaultdict(int)
    mcs_sum = defaultdict(float); mcs_n = defaultdict(int)
    ntb = defaultdict(int)
    conv = defaultdict(list)
    ack_any = defaultdict(int)        # (pol,u) -> delivered episodes (ACK on any tx)
    ack_retx = defaultdict(int)       # (pol,u,min(nretx,4)) -> delivered count at that depth
    secbits = defaultdict(float)      # (u,sec) -> delivered bits (for outage tail)
    secpol = {}                       # (u,sec) -> policy
    trimmed_guard = 0

    for r in dl_rows:
        t = r.get("t"); rnti = r.get("rnti")
        if t is None or rnti not in umap:
            continue
        pol = policy_at(t, times, pols)
        if pol not in POLICY_ORDER:
            continue
        b0 = block_start_at(t, blocks)
        if b0 is None or (t - b0) < warmup_ms:
            continue
        if bad_iv and in_guard(t):
            trimmed_guard += 1
            continue
        u = umap[rnti]; key = (pol, u)
        ntb[key] += 1
        status = r.get("status")
        ack = (status == 1) if status is not None else bool(r.get("ack", 0))
        if ack:
            bits = r.get("tbs", 0) * 8.0
            deliv_bits[key] += bits
            ack_any[key] += 1
            ack_retx[(pol, u, min(r.get("nof_retxs", 0), 4))] += 1
            sec = int((t - times[0]) // 1000)
            secbits[(u, sec)] += bits; secpol[(u, sec)] = pol
        if r.get("nof_retxs", 1) == 0 and status in (0, 1):
            (ftx_ack if status == 1 else ftx_nack)[key] += 1
            if have_mcs and "mcs" in r:
                mcs_sum[key] += r["mcs"]; mcs_n[key] += 1
                conv[pol].append(((t - b0) / 1000.0, r["mcs"]))

    def thr(p, u):
        a = active_s.get(p, 0.0)
        return deliv_bits[(p, u)] / a / 1e6 if a > 0 else 0.0

    def bler(p, u):
        a, n = ftx_ack[(p, u)], ftx_nack[(p, u)]
        return 100.0 * n / (a + n) if (a + n) else float("nan")

    def meanmcs(p, u):
        n = mcs_n[(p, u)]
        return mcs_sum[(p, u)] / n if n else float("nan")

    def residual(p, u):
        # Approx residual loss = first-tx episodes that never delivered after all HARQ retx.
        # Counter-based (no per-pid pairing), so it's only accurate to ~1%; clamped at 0.
        # Exact residual needs pid grouping, but retx here is rare (see mean-retx), so it's ~0.
        f = ftx_ack[(p, u)] + ftx_nack[(p, u)]
        return max(0.0, 100.0 * (1 - ack_any[(p, u)] / f)) if f else float("nan")

    def mean_retx(p, u):
        a = ack_any[(p, u)]
        return sum(k * ack_retx[(p, u, k)] for k in range(5)) / a if a else float("nan")

    def first_try(p, u):
        a = ack_any[(p, u)]
        return 100.0 * ack_retx[(p, u, 0)] / a if a else float("nan")

    def gp_array(p, u):
        # per-1s-interval goodput values (Mbps) for (policy,user)
        return np.array(sorted(secbits[(uu, s)] / 1e6 for (uu, s) in secbits
                               if uu == u and secpol.get((uu, s)) == p))

    def outage(p, u):
        # per-1s-interval goodput (Mbps): mean, p10, p1(worst)
        a = gp_array(p, u)
        if len(a) < 10:
            return (float("nan"),) * 3
        return float(a.mean()), float(np.percentile(a, 10)), float(np.percentile(a, 1))

    def outage_frac(p, u):
        # outage probability = P(1s goodput < target rate), in %
        a = gp_array(p, u)
        return 100.0 * float(np.mean(a < args.outage_threshold)) if len(a) else float("nan")

    # ---- weak user = kept user with lowest overall mean first-tx MCS ----
    weak = None
    if have_mcs and users:
        allmcs = {u: (sum(mcs_sum[(p, u)] for p in POLICY_ORDER),
                      sum(mcs_n[(p, u)] for p in POLICY_ORDER)) for u in users}
        cand = {u: s / n for u, (s, n) in allmcs.items() if n}
        if cand:
            weak = min(cand, key=cand.get)

    if guard_ms > 0:
        print(f"TBs trimmed by reconnect guard: {trimmed_guard}")
    print("\n=== Per-user, per-policy (warm-up + reconnect-guard trimmed) ===")
    hdr = f"{'user':<5}{'policy':<9}{'Goodput(Mbps)':>14}{'BLER(%)':>9}{'meanMCS':>9}{'N':>8}"
    print(hdr); print("-" * len(hdr))
    for u in users:
        tag = "  [WEAK]" if u == weak else ""
        for p in POLICY_ORDER:
            print(f"{u:<5}{POLICY_LABEL[p]:<9}{thr(p,u):>14.2f}"
                  f"{bler(p,u):>9.2f}{meanmcs(p,u):>9.2f}{ntb[(p,u)]:>8}")
        print(f"   ^ {u}{tag}  ({user_name[u]})\n")
    if weak:
        base = thr("none", weak)
        print(f"WEAK USER = {weak} ({user_name[weak]}):")
        for p in ["wrf", "wuf", "ggm"]:
            g = thr(p, weak)
            d = 100 * (g - base) / base if base else float("nan")
            print(f"   {POLICY_LABEL[p]:<8} goodput {g:.2f} Mbps  ({d:+.0f}% vs No-swap)")

    print("\n=== Reliability tail: residual loss (after all HARQ retx) + retx depth ===")
    for u in users:
        tag = "*" if u == weak else " "
        for p in POLICY_ORDER:
            print(f"  {u}{tag} {POLICY_LABEL[p]:<9} residual {residual(p,u):5.2f}%"
                  f"  mean-retx/deliv {mean_retx(p,u):.3f}  first-try {first_try(p,u):5.1f}%")
        print()

    print(f"=== Goodput per 1 s interval (Mbps) + outage = P(rate < {args.outage_threshold}) ===")
    for u in users:
        tag = "*" if u == weak else " "
        for p in POLICY_ORDER:
            m, p10, p1 = outage(p, u)
            print(f"  {u}{tag} {POLICY_LABEL[p]:<9} mean {m:.3f}  p10 {p10:.3f}  p1 {p1:.3f}"
                  f"  outage {outage_frac(p,u):5.1f}%")
        print()

    # ---- figures ----
    x = np.arange(len(users)); w = 0.2

    def grouped(fn, ylabel, title, fname, annotate=True):
        fig, ax = plt.subplots(figsize=(max(6, 1.5 * len(users)), 4.3))
        for j, p in enumerate(POLICY_ORDER):
            vals = [fn(p, u) for u in users]
            bars = ax.bar(x + (j - 1.5) * w, vals, w, label=POLICY_LABEL[p],
                          color=POLICY_COLOR[p], edgecolor="black", linewidth=0.4)
            if annotate:
                for b, v in zip(bars, vals):
                    if np.isfinite(v):
                        ax.annotate(f"{v:.2f}" if v < 10 else f"{v:.1f}",
                                    (b.get_x() + b.get_width() / 2, b.get_height()),
                                    ha="center", va="bottom", fontsize=7)
        xl = [f"{u}*" if u == weak else u for u in users]
        ax.set_xticks(x); ax.set_xticklabels(xl)
        ax.set_xlabel("User  (* = weak user, lowest mean MCS)")
        ax.set_ylabel(ylabel); ax.set_title(title)
        ax.legend(title="Policy", ncol=4, frameon=False,
                  loc="upper center", bbox_to_anchor=(0.5, -0.14))
        fig.tight_layout(); fig.savefig(fname); plt.close(fig); print("wrote", fname)

    grouped(thr, "Delivered DL goodput (Mbps)",
            "DL goodput by user and swap policy (AMC)",
            f"{args.out_prefix}_goodput.png")
    grouped(bler, "First-tx BLER (%)",
            "First-transmission DL BLER by user and swap policy",
            f"{args.out_prefix}_bler.png")
    grouped(residual, "Residual loss after HARQ (%)",
            "Residual DL loss by user and policy (TBs failing all retx)",
            f"{args.out_prefix}_residual.png")
    grouped(mean_retx, "Mean retransmissions per delivered TB",
            "HARQ retx depth by user and policy (lower = more first-try)",
            f"{args.out_prefix}_retx.png")

    # ---- weak user: goodput CCDF (outage curve) + BLER-vs-outage scatter ----
    th = args.outage_threshold
    if weak:
        arrs = {p: gp_array(p, weak) for p in POLICY_ORDER}
        if all(len(arrs[p]) >= 10 for p in POLICY_ORDER):
            # (a) CCDF: P(1s goodput > x), one curve per policy
            fig, ax = plt.subplots(figsize=(7, 4.5))
            for p in POLICY_ORDER:
                xc = arrs[p]; yc = 1.0 - np.arange(len(xc)) / len(xc)
                ax.plot(xc, yc, color=POLICY_COLOR[p], lw=1.6, label=POLICY_LABEL[p])
            ax.axvline(th, ls="--", color="0.4", lw=1)
            ax.text(th, 0.02, f" {th} Mbps target", fontsize=8, color="0.4")
            ax.set_xlabel("Per-1 s goodput  x  (Mbps)")
            ax.set_ylabel("P(goodput > x)")
            ax.set_title(f"Weak user ({user_name[weak]}): goodput CCDF by policy")
            ax.set_ylim(0, 1); ax.legend(frameon=False)
            fig.tight_layout(); fig.savefig(f"{args.out_prefix}_outage_ccdf.png")
            plt.close(fig); print("wrote", f"{args.out_prefix}_outage_ccdf.png")

            # (b) BLER vs outage scatter, one marker per policy
            fig, ax = plt.subplots(figsize=(6.2, 4.5))
            for p in POLICY_ORDER:
                bx = bler(p, weak); oy = outage_frac(p, weak)
                ax.scatter(bx, oy, s=130, color=POLICY_COLOR[p],
                           edgecolor="black", zorder=3)
                ax.annotate(POLICY_LABEL[p], (bx, oy), textcoords="offset points",
                            xytext=(6, 6), fontsize=9)
            ax.set_xlabel("First-tx BLER (%)")
            ax.set_ylabel(f"Goodput outage: P(1 s rate < {th} Mbps) (%)")
            ax.set_title(f"Weak user ({user_name[weak]}): reliability vs outage, by policy")
            fig.tight_layout(); fig.savefig(f"{args.out_prefix}_bler_vs_outage.png")
            plt.close(fig); print("wrote", f"{args.out_prefix}_bler_vs_outage.png")
    if have_mcs:
        grouped(meanmcs, "Mean first-tx MCS",
                "Mean DL MCS by user and swap policy",
                f"{args.out_prefix}_mcs.png")

    if have_mcs and any(conv.values()):
        fig, ax = plt.subplots(figsize=(7, 4.3))
        tmax = max((s for v in conv.values() for s, _ in v), default=0)
        edges = np.arange(0, tmax + 0.5, 0.5); ctr = 0.5 * (edges[:-1] + edges[1:])
        for p in POLICY_ORDER:
            pts = conv.get(p, [])
            if not pts:
                continue
            s = np.array([a for a, _ in pts]); m = np.array([b for _, b in pts])
            idx = np.digitize(s, edges) - 1
            y = [m[idx == k].mean() if np.any(idx == k) else np.nan for k in range(len(ctr))]
            ax.plot(ctr, y, marker="o", ms=3, color=POLICY_COLOR[p], label=POLICY_LABEL[p])
        if warmup_ms > 0:
            ax.axvspan(0, warmup_s, color="0.85", alpha=0.6, label=f"warm-up ({warmup_s:.0f}s)")
        ax.set_xlabel("Seconds into policy block"); ax.set_ylabel("Mean first-tx MCS (all users)")
        ax.set_title("OLLA convergence: MCS vs time since policy switch")
        ax.legend(frameon=False, ncol=3)
        fig.tight_layout(); fig.savefig(f"{args.out_prefix}_olla.png")
        plt.close(fig); print("wrote", f"{args.out_prefix}_olla.png")

    buf = defaultdict(lambda: ([], [])); t0 = times[0]   # keyed by user label
    for r in swap_rows:
        t = r.get("t")
        if t is None:
            continue
        for ue in r.get("users", []):
            rn = ue.get("rnti"); bb = ue.get("buffer_bytes")
            if rn in umap and bb is not None:
                lab = umap[rn]
                buf[lab][0].append((t - t0) / 1000.0); buf[lab][1].append(bb / 1e3)
    if any(buf[u][0] for u in users):
        fig, ax = plt.subplots(figsize=(8, 4.3))
        for u in users:
            pts = sorted(zip(*buf[u])) if buf[u][0] else []
            if pts:
                ts = [a for a, _ in pts]; kb = [b for _, b in pts]
                ax.plot(ts, kb, lw=0.8, label=u + ("*" if u == weak else ""))
        ax.set_xlabel("Time (s)"); ax.set_ylabel("DL backlog buffer_bytes (kB)")
        ax.set_title("Full-buffer check: per-user DL backlog over the run")
        ax.legend(title="User", ncol=max(1, len(users)), frameon=False); ax.set_ylim(bottom=0)
        fig.tight_layout(); fig.savefig(f"{args.out_prefix}_buffer.png")
        plt.close(fig); print("wrote", f"{args.out_prefix}_buffer.png")

    print("\nDone.")


if __name__ == "__main__":
    main()