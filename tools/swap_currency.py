#!/usr/bin/env python3
"""swap_currency.py — CSI-currency & parsimony analysis of a swap run.

Reads a per-RU scheduler log (swap.jsonl) and produces THREE evaluations not
covered by the existing tools, each self-documenting with the full run config
(MCS, occupancy, swap period, policy, epsilon ...) so runs are comparable later.
Writes a .txt sidecar with every number — the sidecar alone is enough to review
or compare a run without shipping the raw logs.

  1. CSI-currency / margin-floor diagnostic  (uses the LOGGED allocations)
     Of the swaps the gNB actually executed that improved the weakest user on
     the DECISION CSI C(t), what fraction no longer improves it on the CSI one
     and two swap-periods later (C(t+1), C(t+2)), and what fraction of the
     predicted weakest-user gain is realised. Quantifies how much benefit is
     lost because the swap acts on sub-dB margins finer than the CSI moves over
     one period. (NOT a channel-aging claim: with two snapshots drift and
     estimation noise are indistinguishable — reported as "currency".)
     PHASE-AWARE: under an A/B (swap on/off) run this section uses ONLY the
     swap-enabled periods, so the A/B toggle (fixed<->swapped at a phase
     boundary) is never miscounted as a CSI-driven swap.

  2. Parsimonious (margin-guarded) swap sweep  (offline WRF replay, needs swap_policies.py)
     Re-replays WRF but only EXECUTES a swap when the weakest-user floor gain
     exceeds a guard tau (dB); sweeps tau -> swaps/period vs Gamma_min kept,
     same-period C(t) and one-period-later C(t+1). "Act rarely."

  3. Decision-cadence sweep  (offline WRF replay, needs swap_policies.py)
     WRF acts only every K-th period (hold between) -> Gamma_min mean and 1%
     tail vs effective decision period. "Look often."

Metric: weakest-user aggregate power  Gamma_min = min_u sum_{r in A(u)} gamma_{u,r}.
Reconnection periods (any user with no CSI) are excluded. The "t" field (ms) keeps
C(t+1)/C(t+2) one/two real swap-periods away. Mirrors the other tools' conventions
(reads policy / rus_per_user / epsilon from the log; writes a .txt sidecar + PDF).

Usage:
  swap_currency.py <swap.jsonl> -o out.png [--mcs 10] [--rbs-per-ru 8] [--n-prb 104]
                   [--min-users 4] [--rus-per-user R] [--mobile] [--speed V]
                   [--tau-list 0.1,0.2,0.3,0.5,1.0] [--cadence-list 1,2,4,8]
                   [--label NAME] [--note "..."]
"""
import argparse, json, os, sys
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# make a sibling swap_policies.py importable regardless of how we're invoked
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

EPS = 1e-12
def db(x): return 10.0 * np.log10(np.maximum(np.asarray(x, float), EPS))

# publication look (same spirit as compare_algorithms.py; degrades gracefully)
RC = {"axes.linewidth": 1.0, "xtick.direction": "in", "ytick.direction": "in",
      "xtick.top": True, "ytick.right": True, "axes.titlesize": 11,
      "axes.labelsize": 11, "xtick.labelsize": 9, "ytick.labelsize": 9,
      "legend.fontsize": 8, "figure.dpi": 120}
try:
    import matplotlib.font_manager as _fm
    if any("STIX" in f.name for f in _fm.fontManager.ttflist):
        RC.update({"font.family": "STIXGeneral", "mathtext.fontset": "stix"})
except Exception:
    pass


def load(path, min_users, rpu_arg, stale_n=0, guard_s=0.0, tmin=None, tmax=None):
    T = []; C = []; ASG = []; CONN = []; SWEN = []; POL = []
    U0 = None; R0 = None; rpu = rpu_arg; eps = None
    pols = {}
    last = {}; t0 = None; prev = None; guard_until = -1.0   # reconnect-guard / stale state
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
        # reconnect-guard: track the connected-RNTI set on EVERY record
        _t = d.get("t")
        if _t is not None and t0 is None: t0 = _t
        _minute = (_t - t0) / 60000.0 if (_t is not None and t0 is not None) else None
        _cur = frozenset(u["rnti"] for u in d.get("users", []) if u.get("rnti", 0) != 0)
        if prev is not None and _cur != prev and _t is not None:
            guard_until = _t + guard_s * 1000.0
        prev = _cur
        us = [e for e in d.get("users", []) if e.get("rnti", 1) != 0 and e.get("csi")]
        if len(us) < min_users:
            continue
        # drop-stale (frozen CSI) + time window + reconnect-guard
        _stale = False
        for e in us:
            _key = tuple(e["csi"]); _k0, _run = last.get(e["rnti"], (None, 0))
            _run = _run + 1 if _key == _k0 else 1
            last[e["rnti"]] = (_key, _run)
            if stale_n and _run > stale_n: _stale = True
        if _stale:
            continue
        if _minute is not None and ((tmin is not None and _minute < tmin) or
                                    (tmax is not None and _minute > tmax)):
            continue
        if _t is not None and _t < guard_until:
            continue
        rlen = len(us[0]["csi"])
        if R0 is None: R0 = rlen
        if rlen != R0: continue
        U = len(us)
        if U0 is None: U0 = U
        if U < U0: continue
        Cp = np.full((U0, R0), np.nan); asg = np.full(R0, -1, int); ok = True
        for e in us:
            u = e.get("u")
            if u is None or u >= U0:
                continue
            csi = e["csi"]
            if len(csi) != R0: ok = False; break
            Cp[u] = csi
            for rb in (e.get("rus") or []):
                if 0 <= rb < R0: asg[rb] = u
        if not ok or np.isnan(Cp).any():
            continue
        T.append(float(d.get("t", len(T))))
        C.append(Cp); ASG.append(asg)
        CONN.append(bool((Cp.max(1) > 1e-5).all()))
        # per-KEPT-period swap_enabled, aligned 1:1 with T/C/ASG/CONN.
        # default True so non-A/B logs (no field) behave exactly as before.
        SWEN.append(bool(d.get("swap_enabled", True)))
        # per-KEPT-period applied policy (None if absent), aligned 1:1 — lets a
        # rotation run be split per policy downstream (--by-policy).
        POL.append(None if p is None else str(p))
    if not C:
        sys.exit("swap_currency: no usable periods in %s" % path)
    if rpu in (None, 0): rpu = max(1, R0 // U0)
    swen_frac = (float(np.mean(SWEN)) if SWEN else None)
    meta = dict(U=U0, R=R0, rpu=int(rpu), epsilon=eps, n=len(C),
                policies=pols, swap_on_frac=swen_frac, POL=POL)
    return np.array(T), C, ASG, np.array(CONN), np.array(SWEN, bool), meta


def modal_period(T, CONN):
    dt = np.diff(T)
    good = dt[(dt > 0) & CONN[1:] & CONN[:-1]]
    return float(np.median(good)) if len(good) else 20.0


def floor_asg(asg, C, U):
    return min((C[u, asg == u].sum() if (asg == u).any() else 0.0) for u in range(U))

def floor_rus(user_rus, C):
    return min(sum(C[u][r] for r in rus) for u, rus in enumerate(user_rus))


def currency(T, C, ASG, CONN, SWEN, U, per, POL=None, pol=None, trim=0):
    """Per-swap CSI-currency over horizons H=1,2 periods.
    If pol is given (with POL, the per-period policy list), count ONLY swaps
    decided under that policy, and require the preceding `trim` periods to be the
    same policy + swap-enabled (drops each phase's re-convergence transient)."""
    if not any((a >= 0).any() for a in ASG):
        return None
    out = {}
    for H in (1, 2):
        nsw = cp = 0; dd_s = dr_s = 0.0
        for i in range(1, len(C) - H):
            if not (CONN[i - 1] and CONN[i] and CONN[i + H]):
                continue
            # phase-aware: the swap decided at i must be a real CSI-driven swap
            # WITHIN an ON phase (both i-1 and i swap-enabled). This excludes OFF
            # periods and the A/B boundary toggles (fixed<->swapped).
            if not (SWEN[i - 1] and SWEN[i]):
                continue
            # per-policy: swap at i must be decided under `pol`, and we must be at
            # least `trim`+1 periods into an uninterrupted `pol` phase.
            if pol is not None:
                lo = i - 1 - trim
                if lo < 0:
                    continue
                if not all(POL[j] == pol and SWEN[j] for j in range(lo, i + 1)):
                    continue
            if not (0.5 * per < T[i] - T[i - 1] < 1.5 * per):
                continue
            if abs((T[i + H] - T[i]) - H * per) > 0.5 * per:
                continue
            if np.array_equal(ASG[i], ASG[i - 1]):
                continue
            dd = floor_asg(ASG[i], C[i], U) - floor_asg(ASG[i - 1], C[i], U)
            dr = floor_asg(ASG[i], C[i + H], U) - floor_asg(ASG[i - 1], C[i + H], U)
            nsw += 1; cp += (dd > 0 and dr < 0); dd_s += max(dd, 0.0); dr_s += dr
        out[H] = dict(n=nsw, counter=cp / max(nsw, 1),
                      realized=dr_s / max(dd_s, 1e-12))
    return out


def _wrf():
    try:
        from swap_policies import policy_wrf
        return policy_wrf
    except Exception:
        return None


def guard_sweep(T, C, CONN, U, rpu, per, taus):
    wrf = _wrf()
    if wrf is None:
        return None
    def rep(tau):
        st = [list(range(u * rpu, u * rpu + rpu)) for u in range(U)]
        sw = 0; n = 0; fC = []; fN = []
        for i in range(len(C)):
            if not CONN[i]:
                continue
            prop, s = wrf(st, C[i], epsilon=1)
            if s["swaps"] + s["replaces"] > 0:
                g = db(floor_rus(prop, C[i])) - db(floor_rus(st, C[i]))
                if tau is None or g > tau:
                    st = prop; sw += 1
            fC.append(db(floor_rus(st, C[i]))); n += 1
            if i + 1 < len(C) and CONN[i + 1] and 0.5 * per < T[i + 1] - T[i] < 1.5 * per:
                fN.append(db(floor_rus(st, C[i + 1])))
        fC = np.array(fC); fN = np.array(fN)
        return dict(swaps=sw / max(n, 1), mean=fC.mean(),
                    p1=np.percentile(fC, 1),
                    realized=(fN.mean() if len(fN) else float("nan")))
    rows = [("baseline", None, rep(None))]
    for t in taus:
        rows.append(("%.2f" % t, t, rep(t)))
    return rows


def cadence_sweep(T, C, CONN, U, rpu, per, Ks):
    wrf = _wrf()
    if wrf is None:
        return None
    def rep(K):
        st = [list(range(u * rpu, u * rpu + rpu)) for u in range(U)]
        sw = 0; n = 0; fC = []; c = 0
        for i in range(len(C)):
            if not CONN[i]:
                continue
            if c % K == 0:
                prop, s = wrf(st, C[i], epsilon=1)
                if s["swaps"] + s["replaces"] > 0:
                    st = prop; sw += 1
            fC.append(db(floor_rus(st, C[i]))); n += 1; c += 1
        fC = np.array(fC)
        return dict(K=K, period_ms=per * K, decisions=1.0 / K,
                    swaps=sw / max(n, 1), mean=fC.mean(), p1=np.percentile(fC, 1))
    return [rep(K) for K in Ks]


def build_config(meta, per, cfg):
    occ = None
    if cfg.get("rbs_per_ru") and cfg.get("n_prb"):
        occ = 100.0 * meta["U"] * meta["rpu"] * cfg["rbs_per_ru"] / cfg["n_prb"]
    polstr = ",".join("%s:%d" % (k, v) for k, v in sorted(meta["policies"].items())) or "n/a"
    return dict(
        label=cfg.get("label") or "", note=cfg.get("note") or "",
        mcs=cfg.get("mcs"), users=meta["U"], rbgs=meta["R"], rus_per_user=meta["rpu"],
        rbs_per_ru=cfg.get("rbs_per_ru"), n_prb=cfg.get("n_prb"),
        occupancy_pct=occ, swap_period_ms=per, policy=polstr, epsilon=meta["epsilon"],
        swap_on_frac=meta["swap_on_frac"], periods=meta["n"],
        mobility=("mobile" if cfg.get("mobile") else "static"), speed=cfg.get("speed"))


def config_lines(cf):
    def v(x, f="%s"):
        return "n/a" if x is None else (f % x)
    return [
        "MCS=%s  users=%d  RBGs=%d  rus_per_user=%d  rbs_per_ru=%s  N_PRB=%s  occupancy=%s"
        % (v(cf["mcs"]), cf["users"], cf["rbgs"], cf["rus_per_user"], v(cf["rbs_per_ru"]),
           v(cf["n_prb"]), v(cf["occupancy_pct"], "%.0f%%")),
        "swap_period=%.0f ms  policy(count)=%s  epsilon=%s  swap_on=%s  mobility=%s  speed=%s  periods=%d"
        % (cf["swap_period_ms"], cf["policy"], v(cf["epsilon"]),
           v(None if cf["swap_on_frac"] is None else 100 * cf["swap_on_frac"], "%.0f%%"),
           cf["mobility"], v(cf["speed"]), cf["periods"]),
    ]


def write_sidecar(path, cf, per, cur, guard, cad, cur_by=None):
    L = ["swap_currency — %s" % (cf["label"] or os.path.basename(path))]
    if cf["note"]: L.append("note: %s" % cf["note"])
    L.append("")
    L.append("## config (for cross-run comparison)")
    L += ["  " + s for s in config_lines(cf)]
    if len(cf["policy"].split(",")) > 1 and not cur_by:
        L.append("  WARNING: multiple policies in this log (rotation run) — "
                 "section [1] mixes policies; re-run with --by-policy (or a single-policy capture).")
    L.append("")
    L.append("## [1] CSI-currency / margin-floor (logged allocations, swap-enabled periods only)")
    if cf["swap_on_frac"] is not None and cf["swap_on_frac"] < 0.99:
        L.append("  (A/B run: OFF periods and phase boundaries excluded; swap_on=%.0f%%)"
                 % (100 * cf["swap_on_frac"]))
    if cur is None:
        L.append("  (log has no allocation field 'rus' — skipped)")
    else:
        for H in (1, 2):
            r = cur[H]
            L.append("  horizon %d period(s) = %.0f ms: swaps=%d  counterproductive=%.1f%%  "
                     "predicted gain realised=%.0f%% (wasted=%.0f%%)"
                     % (H, H * per, r["n"], 100 * r["counter"],
                        100 * r["realized"], 100 * (1 - r["realized"])))
    L.append("")
    if cur_by:
        L.append("## [1b] CSI-currency BY POLICY  (aged-CSI ranking; per-phase, swap-enabled)")
        L.append("  Horizon H=1 period = %.0f ms. 'realised' = fraction of each swap's"
                 % per)
        L.append("  predicted weakest-user gain still present one period later (higher=better).")
        L.append("  %-8s %8s %10s %10s %10s" % ("policy", "swaps", "counter%", "realis%", "wasted%"))
        rankable = []
        for p in sorted(cur_by):
            r = cur_by[p]
            if r is None:
                L.append("  %-8s   (no CSI-driven swaps)" % p)
                continue
            r1 = r[1]
            L.append("  %-8s %8d %9.1f%% %9.0f%% %9.0f%%"
                     % (p, r1["n"], 100 * r1["counter"],
                        100 * r1["realized"], 100 * (1 - r1["realized"])))
            rankable.append((r1["realized"], p, r1["n"]))
        if rankable:
            rankable.sort(reverse=True)
            L.append("  ranking by realised gain (H=1, best first): "
                     + ", ".join("%s %.0f%% (n=%d)" % (p, 100 * v, n) for v, p, n in rankable))
            L.append("  NB: the policy that wins under REAL aged CSI need not be the one that")
            L.append("  wins under instantaneous CSI (Zhang et al. assume instantaneous CSI).")
        L.append("")
    L.append("## [2] Parsimonious margin-guard sweep (WRF replay; Gamma_min dB)")
    if guard is None:
        L.append("  (swap_policies.py not importable — skipped)")
    else:
        base = guard[0][2]
        L.append("  %-9s %9s %10s %9s %13s" % ("tau(dB)", "swaps/pd", "meanGamma",
                                               "@1%", "realizC(t+1)"))
        for name, t, r in guard:
            extra = ""
            if t is not None:
                extra = "  (%.0f%% fewer, dMean %+.2f dB)" % (
                    100 * (1 - r["swaps"] / max(base["swaps"], 1e-9)),
                    r["mean"] - base["mean"])
            L.append("  %-9s %9.2f %10.2f %9.2f %13.2f%s"
                     % (name, r["swaps"], r["mean"], r["p1"], r["realized"], extra))
    L.append("")
    L.append("## [3] Decision-cadence sweep (WRF replay; act every K-th period)")
    if cad is None:
        L.append("  (swap_policies.py not importable — skipped)")
    else:
        b = cad[0]
        L.append("  %-12s %12s %9s %10s %9s" % ("period(ms)", "decisions/pd",
                                                "swaps/pd", "meanGamma", "@1%"))
        for r in cad:
            L.append("  %-12.0f %12.2f %9.2f %10.2f %9.2f  (dMean %+.2f dB)"
                     % (r["period_ms"], r["decisions"], r["swaps"], r["mean"],
                        r["p1"], r["mean"] - b["mean"]))
    txt = "\n".join(L) + "\n"
    with open(path, "w") as f:
        f.write(txt)
    return txt


def make_figure(out, cf, per, cur, guard, cad, cur_by=None):
    with plt.rc_context(RC):
        fig, ax = plt.subplots(1, 3, figsize=(13.5, 4.6))
        a = ax[0]
        if cur_by:
            pols = [p for p in sorted(cur_by) if cur_by[p] is not None]
            xs = np.arange(len(pols)); w = 0.38
            counter = [100 * cur_by[p][1]["counter"] for p in pols]
            wasted = [100 * (1 - cur_by[p][1]["realized"]) for p in pols]
            a.bar(xs - w / 2, counter, w, label="counterproductive", color="tab:red")
            a.bar(xs + w / 2, wasted, w, label="gain wasted", color="tab:orange")
            for x, c_, w_ in zip(xs, counter, wasted):
                a.text(x - w / 2, c_ + 1, "%.0f" % c_, ha="center", fontsize=7)
                a.text(x + w / 2, w_ + 1, "%.0f" % w_, ha="center", fontsize=7)
            a.set_xticks(xs); a.set_xticklabels([p.upper() for p in pols])
            a.set_ylabel("% of executed swaps (H=1)"); a.legend(); a.set_ylim(0, 100)
            a.set_title("(1) CSI currency by policy")
        elif cur is None:
            a.text(0.5, 0.5, "no allocation field\nin log", ha="center", va="center")
            a.set_title("(1) CSI currency / margin floor")
        else:
            hs = [1, 2]; xs = np.arange(len(hs)); w = 0.38
            counter = [100 * cur[H]["counter"] for H in hs]
            wasted = [100 * (1 - cur[H]["realized"]) for H in hs]
            a.bar(xs - w / 2, counter, w, label="counterproductive", color="tab:red")
            a.bar(xs + w / 2, wasted, w, label="gain wasted", color="tab:orange")
            for x, c_, w_ in zip(xs, counter, wasted):
                a.text(x - w / 2, c_ + 1, "%.0f" % c_, ha="center", fontsize=7)
                a.text(x + w / 2, w_ + 1, "%.0f" % w_, ha="center", fontsize=7)
            a.set_xticks(xs); a.set_xticklabels(["%.0f ms" % (H * per) for H in hs])
            a.set_ylabel("% of executed swaps"); a.legend(); a.set_ylim(0, 100)
            a.set_title("(1) CSI currency / margin floor")

        a = ax[1]
        if guard is None:
            a.text(0.5, 0.5, "needs swap_policies.py", ha="center", va="center")
        else:
            tx = [0.0] + [t for _, t, _ in guard[1:]]
            swp = [r["swaps"] for _, _, r in guard]
            mn = [r["mean"] for _, _, r in guard]
            l1 = a.plot(tx, swp, "o-", color="tab:blue", label="swaps/period")
            a.set_xlabel(r"guard $\tau$ (dB)   [0 = full WRF]")
            a.set_ylabel("swaps / period", color="tab:blue")
            a.tick_params(axis="y", colors="tab:blue")
            a2 = a.twinx()
            l2 = a2.plot(tx, mn, "s--", color="tab:green", label=r"mean $\Gamma_{\min}$")
            a2.set_ylabel(r"mean $\Gamma_{\min}$ (dB)", color="tab:green")
            a2.tick_params(axis="y", colors="tab:green")
            a.legend(l1 + l2, [h.get_label() for h in l1 + l2], loc="upper right")
        a.set_title(r"(2) Parsimonious guard: act rarely")

        a = ax[2]
        if cad is None:
            a.text(0.5, 0.5, "needs swap_policies.py", ha="center", va="center")
        else:
            pm = [r["period_ms"] for r in cad]
            a.plot(pm, [r["mean"] for r in cad], "o-", label=r"mean $\Gamma_{\min}$")
            a.plot(pm, [r["p1"] for r in cad], "s--", label="1% tail")
            a.set_xlabel("effective decision period (ms)")
            a.set_ylabel(r"$\Gamma_{\min}$ (dB)"); a.legend()
        a.set_title("(3) Cadence: look often")

        title = "Swap currency & parsimony"
        if cf["label"]: title += "  —  %s" % cf["label"]
        fig.suptitle(title, fontsize=12, y=0.99)
        foot = "   |   ".join(config_lines(cf))
        fig.text(0.5, 0.005, foot, ha="center", va="bottom", fontsize=7.5, color="0.25")
        fig.tight_layout(rect=(0, 0.045, 1, 0.95))
        fig.savefig(out, dpi=300, bbox_inches="tight")
        fig.savefig(os.path.splitext(out)[0] + ".pdf", bbox_inches="tight")
        plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("swaplog")
    ap.add_argument("-o", "--out", default="swap_currency.png")
    ap.add_argument("--mcs", default=None, help="fixed DL MCS used (recorded for comparison)")
    ap.add_argument("--rbs-per-ru", type=int, default=None)
    ap.add_argument("--n-prb", type=int, default=104, help="sounded PRBs, for occupancy")
    ap.add_argument("--min-users", type=int, default=4)
    ap.add_argument("--rus-per-user", type=int, default=None)
    ap.add_argument("--mobile", action="store_true")
    ap.add_argument("--speed", default=None)
    ap.add_argument("--tau-list", default="0.1,0.2,0.3,0.5,1.0")
    ap.add_argument("--cadence-list", default="1,2,4,8")
    ap.add_argument("--by-policy", action="store_true",
                    help="rotation run: split section [1] CSI-currency per applied policy")
    ap.add_argument("--phase-trim", type=int, default=0,
                    help="drop the first N periods after each policy change (re-convergence transient)")
    ap.add_argument("--reconnect-guard", type=float, default=0.0, metavar="SEC",
                    help="drop SEC seconds after every change of the connected-RNTI set")
    ap.add_argument("--drop-stale", type=int, default=0, metavar="N",
                    help="drop periods where a user's CSI is frozen > N consecutive records")
    ap.add_argument("--tmin", type=float, default=None, help="window start, minutes since first record")
    ap.add_argument("--tmax", type=float, default=None, help="window end, minutes since first record")
    ap.add_argument("--label", default=None)
    ap.add_argument("--note", default=None)
    a = ap.parse_args()

    T, C, ASG, CONN, SWEN, meta = load(a.swaplog, a.min_users, a.rus_per_user,
                                       a.drop_stale, a.reconnect_guard, a.tmin, a.tmax)
    per = modal_period(T, CONN)
    U, rpu = meta["U"], meta["rpu"]
    taus = [float(x) for x in a.tau_list.split(",") if x.strip()]
    Ks = [int(x) for x in a.cadence_list.split(",") if x.strip()]

    cur = currency(T, C, ASG, CONN, SWEN, U, per)
    cur_by = None
    if a.by_policy:
        POL = meta["POL"]
        pols = sorted({p for p, s in zip(POL, SWEN)
                       if s and p and str(p).lower() not in ("none", "off", "fixed")})
        cur_by = {p: currency(T, C, ASG, CONN, SWEN, U, per,
                              POL=POL, pol=p, trim=a.phase_trim) for p in pols}
        if not cur_by:
            print("swap_currency: --by-policy set but no swap-enabled policy phases found")
            cur_by = None
    guard = guard_sweep(T, C, CONN, U, rpu, per, taus)
    cad = cadence_sweep(T, C, CONN, U, rpu, per, Ks)

    cf = build_config(meta, per, dict(
        label=a.label or os.path.basename(a.swaplog), note=a.note, mcs=a.mcs,
        rbs_per_ru=a.rbs_per_ru, n_prb=a.n_prb, mobile=a.mobile, speed=a.speed))

    side = os.path.splitext(a.out)[0] + ".txt"
    txt = write_sidecar(side, cf, per, cur, guard, cad, cur_by=cur_by)
    sys.stdout.write(txt)
    make_figure(a.out, cf, per, cur, guard, cad, cur_by=cur_by)
    print("wrote %s , %s and %s" % (a.out, os.path.splitext(a.out)[0] + ".pdf", side))


if __name__ == "__main__":
    main()