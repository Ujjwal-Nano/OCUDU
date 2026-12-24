#!/usr/bin/env python3
"""decode_reliability.py - decode-metric (weakest-RESOURCE) reliability analysis.

Joins the per-TB DL HARQ log (dl_harq.jsonl: {slot, rnti, ack, tbs}) with the
per-RU scheduler log (swap.jsonl) by shared SFN slot (wraps at 20480; both logs
are chronological so each is unwrapped in record order), and answers the question
the summed-power metric (Gamma_min) cannot:

  One TB is coded across a user's RUs with a single MCS, so a deep notch in ANY
  one allocated RU fails the whole block, regardless of the total power. Hence DL
  BLER is governed by the user's WEAKEST allocated RU (min over its RUs), not by
  the SUM (Gamma_min) that max-min swapping optimizes. On a frequency-selective
  channel these diverge, and the policy ranking flips between the two metrics.

Writes four separate publication-grade figures (PNG + PDF) named from -o's stem:
  <stem>_bler_vs_power.{png,pdf}  : weakest-user BLER vs SUM (Gamma_min) and vs
      MIN allocated RU power, each with a 95% CI band. SUM is scrambled; MIN is
      the monotone decode metric.
  <stem>_resource_outage.{png,pdf}: weakest-RESOURCE outage by scheme (no-swap vs
      each policy) - the decode-metric analog of the Gamma_min outage plot. The
      swap lifts the weakest RU; resource-centric policies (WRF/GGM) beat the
      user-centric WUF here (reverse of the Gamma_min plot).
  <stem>_link_curve.{png,pdf}     : weakest-user BLER vs weakest-resource power
      (the decode link curve), with the OPERATING REGION shaded, the sparse
      low-confidence tail greyed, a 95% CI band, and the power X* that meets the
      chosen BLER target drawn in.
  <stem>_perue_bler.{png,pdf}     : per-UE BLER per phase (the relabeling check).
And a .txt sidecar with all tables.

BLER-vs-power is estimated with a SLIDING (overlapping) window: the curve is
sampled every --bler-step dB but each point averages a --bler-window dB window,
so it is smooth AND every point keeps enough TBs (a finer fixed bin would only
add noise). --bler-window is the real smoothness knob.

The "weakest user" each period is argmin over users of the SUMMED allocated power
(= the Gamma_min user), so the resource plots line up with the Gamma_min plot.

Usage:
  decode_reliability.py <dl_harq.jsonl> --swap <swap.jsonl> -o out.png
      [--mcs 8] [--rbs-per-ru 8] [--n-prb 104] [--min-users 4]
      [--bler-target 0.15] [--bler-step 0.5] [--bler-window 2.0]
      [--min-tbs 200] [--operating-frac 0.01] [--label NAME] [--note "..."]

NOTE: 'csi' here is the per-RU channel gain (|H|^2 over subcarriers), not SINR,
so MIN-RU is a strong but imperfect BLER predictor (a residual rise can appear at
high power from interference / stale CSI in fast-fading moments). The exact decode
metric is the effective SINR (EESM/MIESM); min-RU is its proxy.
"""
import argparse, json, os, sys
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

WRAP = 20480
EPS = 1e-12
def db(x): return 10.0 * np.log10(np.maximum(np.asarray(x, float), EPS))

RC = {"axes.linewidth": 1.0, "xtick.direction": "in", "ytick.direction": "in",
      "xtick.top": True, "ytick.right": True, "axes.titlesize": 12,
      "axes.labelsize": 12, "xtick.labelsize": 10, "ytick.labelsize": 10,
      "legend.fontsize": 9.5, "figure.dpi": 120, "lines.solid_capstyle": "round"}
try:
    import matplotlib.font_manager as _fm
    if any("STIX" in f.name for f in _fm.fontManager.ttflist):
        RC.update({"font.family": "serif", "mathtext.fontset": "stix"})
except Exception:
    pass

POLICY_STYLE = {"off": ("#d62728", "no swap"), "wrf": ("#1f77b4", "WRF"),
                "wuf": ("#ff7f0e", "WUF"), "ggm": ("#2ca02c", "GGM")}
PHASE_ORDER = ["off", "wrf", "wuf", "ggm"]


def cdf_pts(vals, n=320, omax=0.5):
    """Log-spaced (outage, value) points of the empirical CDF, for a clean outage
    plot with markers instead of 1e5 raw points."""
    s = np.sort(np.asarray(vals, float)); N = len(s)
    if N == 0:
        return np.array([]), np.array([])
    o = np.logspace(np.log10(1.0 / N), np.log10(omax), n)
    k = np.clip((o * N).astype(int), 0, N - 1)
    return o, s[k]


def ci95_pct(tot, nk):
    """Binomial 95% CI half-width in percent for BLER=nk/tot (sparse -> wide)."""
    tot = np.maximum(np.asarray(tot, float), 1.0)
    p = np.asarray(nk, float) / tot
    return 100.0 * 1.96 * np.sqrt(p * (1 - p) / tot)


def load_swap(path, min_users):
    """Per period: summed and min allocated-RU power per user, policy, swap_enabled,
    unwrapped SFN slot, plus rnti->user map and meta."""
    uw = []; served = []; minru = []; pol = []; swen = []
    rnti2u = {}; U0 = None; R0 = None; eps = None; rpu = None; pols = {}
    prev_slot = None; prev_uw = 0
    for ln in open(path):
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if eps is None: eps = d.get("epsilon")
        if rpu is None: rpu = d.get("rus_per_user")
        p = d.get("policy")
        if p is not None: pols[p] = pols.get(p, 0) + 1
        us = [e for e in d.get("users", [])
              if e.get("rnti", 0) and e.get("csi") and e.get("rus")]
        if len(us) < min_users:
            continue
        if R0 is None: R0 = len(us[0]["csi"])
        if U0 is None: U0 = len(us)
        if len(us) < U0:
            continue
        sv = np.full(U0, np.nan); mr = np.full(U0, np.nan); ok = True
        for e in us:
            u = e.get("u")
            if u is None or u >= U0:
                continue
            rnti2u[int(e["rnti"])] = u
            csi = e["csi"]; rr = [r for r in e["rus"] if 0 <= r < len(csi)]
            if not rr:
                ok = False; break
            pw = np.array([csi[r] for r in rr], float)
            sv[u] = pw.sum(); mr[u] = db(pw.min())
        if not ok or np.isnan(sv).any():
            continue
        slot = int(d.get("slot", 0))
        if prev_slot is not None and slot - prev_slot < -WRAP // 2:
            prev_uw += WRAP
        uw.append(prev_uw + slot); prev_slot = slot
        served.append(sv); minru.append(mr)
        pol.append(str(p)); swen.append(int(d.get("swap_enabled", 1)))
    if not served:
        sys.exit("decode_reliability: no usable swap periods in %s" % path)
    meta = dict(U=U0, R=R0, rpu=rpu, epsilon=eps, policies=pols, n=len(served))
    return (np.array(uw), np.array(served), np.array(minru),
            np.array(pol, object), np.array(swen), rnti2u, meta)


def analyse(dl_path, uw, phase, weak, weak_sumdb, weak_minru, rnti2u, U, grid):
    """Stream dl_harq, join by slot; accumulate weakest-user TB counts per fine
    power bin (vs SUM and vs MIN), and per-UE per-phase BLER counts."""
    nb = len(grid) - 1
    St = {"sum": np.zeros(nb), "min": np.zeros(nb)}
    Sn = {"sum": np.zeros(nb), "min": np.zeros(nb)}
    petot = {}; penk = {}
    j = 0; P = len(uw); prev_slot = None; prev_uw = 0; ntb = 0
    for ln in open(dl_path):
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        r = d.get("rnti"); ack = d.get("ack")
        if r is None or ack is None:
            continue
        u = rnti2u.get(int(r))
        if u is None:
            continue
        slot = int(d.get("slot", 0))
        if prev_slot is not None and slot - prev_slot < -WRAP // 2:
            prev_uw += WRAP
        cur = prev_uw + slot; prev_slot = slot
        while j + 1 < P and uw[j + 1] <= cur:
            j += 1
        nack = int(ack == 0); ntb += 1
        ph = phase[j]
        petot[(u, ph)] = petot.get((u, ph), 0) + 1
        penk[(u, ph)] = penk.get((u, ph), 0) + nack
        if u == weak[j]:
            for k, val in (("sum", weak_sumdb[j]), ("min", weak_minru[j])):
                b = int(np.digitize(val, grid) - 1)
                if 0 <= b < nb:
                    St[k][b] += 1; Sn[k][b] += nack
    return dict(St=St, Sn=Sn, petot=petot, penk=penk, ntb=ntb)


def config_lines(cf):
    def v(x, f="%s"): return "n/a" if x is None else (f % x)
    return [
        "MCS=%s  users=%d  RBGs=%s  rus_per_user=%s  rbs_per_ru=%s  N_PRB=%s  occupancy=%s"
        % (v(cf["mcs"]), cf["users"], v(cf["rbgs"]), v(cf["rpu"]), v(cf["rbs_per_ru"]),
           v(cf["n_prb"]), v(cf["occupancy_pct"], "%.0f%%")),
        "policy(count)=%s  epsilon=%s  swap_on=%s  periods=%d"
        % (cf["policy"], v(cf["epsilon"]),
           v(None if cf["swap_on"] is None else 100 * cf["swap_on"], "%.0f%%"), cf["periods"]),
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dl_harq")
    ap.add_argument("--swap", required=True, help="swap.jsonl (rnti->user + per-RU powers + policy)")
    ap.add_argument("-o", "--out", default="decode_reliability.png", help="output stem (figures get suffixes)")
    ap.add_argument("--mcs", default=None)
    ap.add_argument("--rbs-per-ru", type=int, default=None)
    ap.add_argument("--n-prb", type=int, default=104)
    ap.add_argument("--min-users", type=int, default=4)
    ap.add_argument("--bler-target", type=float, default=0.15,
                    help="BLER target; its required min-RU power X* is drawn on the link curve")
    ap.add_argument("--bler-step", type=float, default=0.5,
                    help="power resolution (dB) at which the BLER curve is sampled")
    ap.add_argument("--bler-window", type=float, default=2.0,
                    help="sliding-window width (dB) that smooths the BLER curve "
                         "(larger = smoother; this is the smoothness knob, not --bler-step)")
    ap.add_argument("--min-tbs", type=int, default=200, help="min TBs in a window to plot a BLER point")
    ap.add_argument("--operating-frac", type=float, default=0.01,
                    help="a power bin is 'operating' (dense/trusted) if its window holds at least this "
                         "fraction of the weakest-user TBs; sparser bins are greyed")
    ap.add_argument("--label", default=None)
    ap.add_argument("--note", default=None)
    a = ap.parse_args()

    uw, served, minru, pol, swen, rnti2u, meta = load_swap(a.swap, a.min_users)
    U = meta["U"]; idx = np.arange(len(uw))
    weak = served.argmin(axis=1)                      # Gamma_min user (argmin SUM)
    weak_sumdb = db(served[idx, weak])
    weak_minru = minru[idx, weak]
    phase = np.where(swen == 1, pol, "off")
    schemes = [p for p in PHASE_ORDER if (phase == p).any()]

    # ---- fine binning + sliding-window smoothed BLER-vs-power ----
    grid = np.arange(-40.0, 2.0001, a.bler_step)
    res = analyse(a.dl_harq, uw, phase, weak, weak_sumdb, weak_minru, rnti2u, U, grid)
    cen = 0.5 * (grid[:-1] + grid[1:])

    def smooth(metric):
        """Overlapping window: fine sampling, window=bler_window dB -> smooth curve,
        each point well-sampled. Returns x, BLER%, CI%, window TB count."""
        tot = res["St"][metric]; nk = res["Sn"][metric]
        half = max(int(round(a.bler_window / 2.0 / a.bler_step)), 0)
        kern = np.ones(2 * half + 1)
        st = np.convolve(tot, kern, "same"); sn = np.convolve(nk, kern, "same")
        ok = st >= a.min_tbs
        return cen[ok], 100 * sn[ok] / np.maximum(st[ok], 1.0), ci95_pct(st[ok], sn[ok]), st[ok]

    Lx, Ly, Le, Lc = smooth("min")    # decode link curve
    Sx, Sy, Se, Sc = smooth("sum")    # vs summed power

    # ---- weakest-RESOURCE (min-RU) outage percentiles + gains ----
    def pct(arr, q): return float(np.percentile(arr, q)) if len(arr) else float("nan")
    minru_by = {p: weak_minru[phase == p] for p in schemes}
    base_arr = minru_by.get("off", weak_minru)
    outage_rows = [(p, pct(minru_by[p], 10), pct(minru_by[p], 1), pct(minru_by[p], 0.1),
                    pct(minru_by[p], 1) - pct(base_arr, 1)) for p in schemes]

    # ---- threshold X* for the BLER target (from the smoothed link curve) ----
    Xstar = None
    if len(Lx):
        order = np.argsort(Lx); xs = Lx[order]; ys = Ly[order]
        below = np.where(ys <= 100 * a.bler_target)[0]
        Xstar = float(xs[below[0]]) if len(below) else None

    rel_rows = [(p, 100 * float(np.mean(minru_by[p] > Xstar))) for p in schemes] if Xstar is not None else []

    # ---- operating region (dense/trusted bins of the link curve) ----
    total_tb = res["St"]["min"].sum()
    trust_min = max(a.min_tbs, a.operating_frac * total_tb)
    op_mask = Lc >= trust_min
    op_lo = float(Lx[op_mask].min()) if op_mask.any() else None
    op_hi = float(Lx[op_mask].max()) if op_mask.any() else None

    # ---- config ----
    occ = (100.0 * U * meta["rpu"] * a.rbs_per_ru / a.n_prb
           if (meta["rpu"] and a.rbs_per_ru and a.n_prb) else None)
    polstr = ",".join("%s:%d" % (k, v) for k, v in sorted(meta["policies"].items())) or "n/a"
    cf = dict(mcs=a.mcs, users=U, rbgs=meta["R"], rpu=meta["rpu"], rbs_per_ru=a.rbs_per_ru,
              n_prb=a.n_prb, occupancy_pct=occ, policy=polstr, epsilon=meta["epsilon"],
              swap_on=float(np.mean(swen == 1)), periods=meta["n"],
              label=a.label or os.path.basename(a.dl_harq), note=a.note)

    # ---- per-UE BLER per phase + bottleneck ----
    peb = {}
    for u in range(U):
        for ph in schemes:
            t = res["petot"].get((u, ph), 0)
            peb[(u, ph)] = (100 * res["penk"][(u, ph)] / t) if t else float("nan")
    u_overall = {u: (sum(res["penk"].get((u, p), 0) for p in schemes)
                     / max(sum(res["petot"].get((u, p), 0) for p in schemes), 1)) for u in range(U)}
    bottleneck = max(u_overall, key=u_overall.get)

    def at_int(x, y):
        out = []
        if not len(x): return out
        for d in range(int(np.floor(x.min())), int(np.ceil(x.max())) + 1):
            i = int(np.argmin(np.abs(x - d)))
            if abs(x[i] - d) <= a.bler_step: out.append((d, y[i]))
        return out

    # ================= SIDECAR =================
    side = os.path.splitext(a.out)[0] + ".txt"
    L = ["decode_reliability - %s" % cf["label"]]
    if cf["note"]: L.append("note: %s" % cf["note"])
    L += ["", "## config", *["  " + s for s in config_lines(cf)],
          "  bler curve: window=%.1f dB step=%.2f dB (sliding/overlapping); operating frac=%.3f"
          % (a.bler_window, a.bler_step, a.operating_frac), ""]
    L.append("## [a] weakest-user BLER vs power (smoothed; monotone against MIN RU, scrambled against SUM)")
    L.append("  vs MIN RU           " + " ".join("%d:%.1f%%" % (d, b) for d, b in at_int(Lx, Ly)))
    L.append("  vs SUM (Gamma_min)  " + " ".join("%d:%.1f%%" % (d, b) for d, b in at_int(Sx, Sy)))
    if op_lo is not None:
        L.append("  operating region (window >= %.0f%% of TBs): %.1f .. %.1f dB min-RU"
                 % (100 * a.operating_frac, op_lo, op_hi))
    L += ["", "## [b] weakest-RESOURCE (min-RU) outage percentiles by scheme (dB) + gain@1%% vs no-swap"]
    L.append("  %-7s %9s %9s %9s %10s" % ("scheme", "@10%", "@1%", "@0.1%", "gain@1%"))
    for p, p10, p1, p01, g in outage_rows:
        L.append("  %-7s %9.2f %9.2f %9.2f %+10.2f" % (POLICY_STYLE[p][1], p10, p1, p01, g))
    L += ["", "## [c] reliability at the BLER target"]
    if Xstar is not None:
        L.append("  target BLER=%.0f%%  ->  required weakest-resource power X*=%.1f dB" % (100 * a.bler_target, Xstar))
        L.append("  %-7s %s" % ("scheme", "P(weakest resource > X*)  [higher=better]"))
        for p, rel in rel_rows:
            L.append("  %-7s %6.2f%%" % (POLICY_STYLE[p][1], rel))
    else:
        L.append("  (BLER target %.0f%% is below the link-curve floor - no X*)" % (100 * a.bler_target))
    L += ["", "## [d] per-UE BLER per phase (%%)   bottleneck user = u%d (%.1f%% overall)"
          % (bottleneck, 100 * u_overall[bottleneck])]
    L.append("  user   " + "  ".join("%7s" % POLICY_STYLE[p][1] for p in schemes))
    for u in range(U):
        L.append("  u%-4d  " % u + "  ".join("%6.1f " % peb[(u, p)] for p in schemes))
    L += ["", "REMINDER: 'weakest user'=argmin SUM power. The weakest-user BLER metric can",
          "improve by RELABELING (swap raises the bottleneck's power so a healthier user",
          "becomes 'weakest'); check the per-UE table for the real per-user change."]
    txt = "\n".join(L) + "\n"
    open(side, "w").write(txt)
    sys.stdout.write(txt)

    # ================= FIGURES (separate, publication-grade) =================
    bse = os.path.splitext(a.out)[0]; written = []
    def save(fig, suffix):
        png = bse + "_" + suffix + ".png"
        fig.savefig(png, dpi=220, bbox_inches="tight")
        fig.savefig(bse + "_" + suffix + ".pdf", bbox_inches="tight")
        plt.close(fig); written.append(png)

    with plt.rc_context(RC):
        # (1) BLER vs power metric (smooth + CI band)
        fig, ax = plt.subplots(figsize=(7.0, 4.7))
        ax.plot(Lx, Ly, color="#1f77b4", lw=2.4, label="vs MIN allocated RU power (decode metric)")
        ax.fill_between(Lx, Ly - Le, Ly + Le, color="#1f77b4", alpha=0.18, lw=0)
        ax.plot(Sx, Sy, color="#d62728", lw=2.4, label=r"vs $\Gamma_{min}$ (SUM of RU powers)")
        ax.fill_between(Sx, Sy - Se, Sy + Se, color="#d62728", alpha=0.15, lw=0)
        ax.set_xlabel("weakest-user power metric (dB)"); ax.set_ylabel("DL BLER (%)")
        ax.set_title("DL BLER follows the weakest RU, not the summed power")
        ax.grid(alpha=0.3, which="both"); ax.set_ylim(0, None); ax.legend()
        fig.tight_layout(); save(fig, "bler_vs_power")

        # (2) weakest-RESOURCE outage by scheme (algocmp style)
        fig, ax = plt.subplots(figsize=(7.4, 4.8))
        MARK = {"off": "", "wrf": "o", "wuf": "s", "ggm": "^"}
        for p in schemes:
            o, v = cdf_pts(minru_by[p]); c, lab = POLICY_STYLE[p]
            ax.semilogx(o, v, color=c, lw=2.3, marker=MARK.get(p, ""), ms=6.5, mfc="none",
                        mew=1.7, markevery=max(len(o) // 8, 1), label=lab)
        ax.set_xlabel(r"outage probability  $P(\Gamma_{res} < \Gamma_{th})$")
        ax.set_ylabel(r"weakest-resource power threshold  $\Gamma_{res}$ (dB)")
        ax.set_title("Weakest-RESOURCE outage: swap vs no swap")
        ax.grid(alpha=0.3, which="both"); ax.set_xlim(3e-4, 0.3); ax.legend(ncol=2)
        fig.tight_layout(); save(fig, "resource_outage")

        # (3) decode link curve: operating region + CI band + X*
        fig, ax = plt.subplots(figsize=(7.2, 4.8))
        ymax = min(100.0, float((Ly + Le).max()) * 1.10) if len(Ly) else 100.0
        ax.set_ylim(0, ymax)
        if op_lo is not None:
            ax.axvspan(op_lo, op_hi, color="0.90", zorder=0)
            ax.text(op_hi, ymax * 0.97, "operating region ", fontsize=9, va="top", ha="right", color="0.45")
        # sparse (low-confidence) bins greyed, broken at the operating region so the
        # low-power and high-power tails are not joined by a spurious line
        if op_lo is not None and (~op_mask).any():
            y_sparse = np.where(op_mask, np.nan, Ly)
            ax.plot(Lx, y_sparse, color="0.55", lw=1.6, ls=":", zorder=4)
        ax.plot(Lx, Ly, color="#1f77b4", lw=2.5, zorder=3)
        ax.fill_between(Lx, Ly - Le, Ly + Le, color="#1f77b4", alpha=0.2, lw=0, zorder=1)
        if Xstar is not None:
            ax.axhline(100 * a.bler_target, ls="--", color="0.4", lw=1.1)
            ax.axvline(Xstar, ls="--", color="0.4", lw=1.1)
            ax.annotate(r"$X^*$=%.1f dB  (%.0f%% BLER)" % (Xstar, 100 * a.bler_target),
                        xy=(Xstar, 100 * a.bler_target),
                        xytext=(Xstar + 2.0, 100 * a.bler_target + ymax * 0.17),
                        fontsize=9.5, color="0.2", arrowprops=dict(arrowstyle="-|>", color="0.3", lw=1.2))
        ax.set_xlabel("weakest-resource power  (min allocated RU, dB)"); ax.set_ylabel("DL BLER (%)")
        ax.set_title("Decode link curve (invert for a BLER target)")
        ax.grid(alpha=0.3, which="both")
        fig.tight_layout(); save(fig, "link_curve")

        # (4) per-UE BLER per phase
        fig, ax = plt.subplots(figsize=(7.0, 4.5))
        w = 0.8 / max(len(schemes), 1); xs = np.arange(U)
        for i, p in enumerate(schemes):
            ax.bar(xs + (i - (len(schemes) - 1) / 2) * w, [peb[(u, p)] for u in range(U)],
                   w, color=POLICY_STYLE[p][0], label=POLICY_STYLE[p][1])
        ax.set_xticks(xs); ax.set_xticklabels(["u%d" % u for u in range(U)])
        ax.set_ylabel("DL BLER (%)"); ax.set_title("Per-UE BLER per phase (relabeling check)")
        ax.grid(axis="y", alpha=0.3); ax.legend(ncol=2)
        fig.tight_layout(); save(fig, "perue_bler")

    print("\nwrote sidecar: %s\nwrote figures:\n  %s" % (side, "\n  ".join(written)))


if __name__ == "__main__":
    main()