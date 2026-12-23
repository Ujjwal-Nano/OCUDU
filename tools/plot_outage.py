#!/usr/bin/env python3
"""plot_outage.py — weakest-user OUTAGE curves from swap logs (power only).

Curves (no enumeration, runs in seconds):
    WRF eps=...   : one curve per swap log (eps read from each log)
    no swap (best fixed)   : one static assignment chosen up front
                             (Hungarian on mean CSI + local-search refinement)
    no swap (operational, measured) : the real swap-OFF periods of an A/B run
    no swap (random fixed) : one random static assignment (seeded)
Baselines are computed from the FIRST log (or --baseline-log).
Arrows at 1 % and 0.1 % outage mark the gain of the best swap curve over
best-fixed.

A/B RUNS (swap_ab_period > 0): the applied log alternates swap-ON / swap-OFF.
This tool now uses the swap_enabled flag: the WRF/swap curve is built from
swap-ON periods ONLY (the OFF periods are the fixed partition and would drag
the swap curve's tail down ~1 dB, under-reporting the gain), the fixed
baselines are evaluated on the swap-ON CSI, and the swap-OFF periods are shown
as a MEASURED operational no-swap curve. Non-A/B logs (all swap_enabled=1) are
unaffected.

Usage:
  python3 plot_outage.py eps1.swap.jsonl eps2.swap.jsonl eps4.swap.jsonl
        [--rus-per-user 4] [--xmin 5e-4] [--xmax 0.1] [--seed 0]
        [--baseline-log FILE] [-o NAME.png] [--outdir DIR]
"""

import argparse, json, os, re, sys, math
import numpy as np
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from scipy.optimize import linear_sum_assignment

EPS = 1e-12
# marker style per epsilon, matching the algorithm-comparison plot
WRF_MARK = {1: "o", 2: "X", 4: "s"}
WRF_PHASE = {1: 0.15, 2: 0.50, 4: 0.85}


def floor_series(C, asg):
    served = np.stack([C[:, u, asg[u]].sum(axis=1) for u in range(len(asg))], axis=1)
    return served.min(axis=1)


def make_score(spec):
    """Selection criterion for 'best fixed' (higher is better), on weakest-user dB.
    'mean-db' (default) | 'mean' (linear) | 'p<q>' = q-th percentile, e.g. p1, p0.1"""
    if spec == "mean":
        return lambda fl: fl.mean()
    if spec == "mean-db":
        return lambda fl: (10 * np.log10(np.maximum(fl, EPS))).mean()
    if spec.startswith("p"):
        q = float(spec[1:])
        return lambda fl: np.percentile(10 * np.log10(np.maximum(fl, EPS)), q)
    sys.exit("--best-by must be mean-db, mean or p<percent> (e.g. p1, p0.1)")


def best_fixed(C, U, rpu, score_fn, restarts, rng):
    """Best static assignment without full enumeration (63M partitions at 16 RUs).
    Local search (RU swaps between users / with unused RUs) on score_fn(floor),
    from a Hungarian start on mean CSI plus `restarts` random starts; best kept."""
    R = C.shape[2]
    score = lambda a: score_fn(floor_series(C, a))

    def local_search(asg):
        best = score(asg)
        improved = True
        while improved:
            improved = False
            unused = sorted(set(range(R)) - {r for g in asg for r in g})
            moves = []
            for u in range(U):
                for i in range(rpu):
                    for v in range(u + 1, U):
                        for j in range(rpu):
                            moves.append(("swap", u, i, v, j))
                    for r in unused:
                        moves.append(("repl", u, i, r, None))
            for kind, u, i, x, j in moves:
                a = [list(g) for g in asg]
                if kind == "swap":
                    a[u][i], a[x][j] = a[x][j], a[u][i]
                else:
                    a[u][i] = x
                sc = score(a)
                if sc > best + 1e-12:
                    asg, best, improved = a, sc, True
                    break
        return asg, best

    mean = C.mean(axis=0)
    rows, cols = linear_sum_assignment(-np.repeat(mean, rpu, axis=0))
    start = [[] for _ in range(U)]
    for r, c in zip(rows, cols):
        start[r // rpu].append(int(c))
    cands = [start] + [random_fixed(U, R, rpu, rng) for _ in range(restarts)]
    return max((local_search(c) for c in cands), key=lambda t: t[1])[0]


def n_assignments(U, R, rpu):
    """Number of distinct allocations: C(R,rpu)*C(R-rpu,rpu)*..."""
    n, left = 1, R
    for _ in range(U):
        n *= math.comb(left, rpu)
        left -= rpu
    return n


def all_assignments(U, R, rpu):
    """Every way to give each of U users a disjoint set of rpu RUs out of R."""
    import itertools

    def rec(u, left):
        if u == U:
            yield []
            return
        for combo in itertools.combinations(left, rpu):
            rest = [r for r in left if r not in combo]
            for tail in rec(u + 1, rest):
                yield [list(combo)] + tail

    yield from rec(0, list(range(R)))


def random_fixed(U, R, rpu, rng):
    pick = rng.permutation(R)[: U * rpu]
    return [sorted(int(x) for x in pick[u * rpu:(u + 1) * rpu]) for u in range(U)]


def load(path, min_users, stale_n=0, tmin=None, tmax=None, guard_s=0.0):
    """Read a swap log.
    min_users=None -> use the max #active users seen.
    tmin/tmax      -> keep only records in [tmin, tmax] minutes since the first record.
    guard_s>0      -> drop guard_s seconds after any change of the connected-RNTI
                      set (reconnection / attach / detach transient).
    stale_n>0      -> drop slots where a user's CSI vector is frozen for more than
                      stale_n consecutive records.
    Also reads swap_enabled (default 1) per record so an A/B run can be split into
    swap-on and swap-off periods downstream."""
    recs, events = [], []
    meta = {"policy": None, "rus_per_user": None, "epsilon": None}
    last, maxrun = {}, {}
    t0, prev, guard_until = None, None, -1
    for ln in open(path):
        ln = ln.strip()
        if not ln:
            continue
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if meta["policy"] is None and d.get("policy") is not None:
            meta["policy"] = str(d["policy"])
        if meta["rus_per_user"] is None and d.get("rus_per_user") is not None:
            meta["rus_per_user"] = int(d["rus_per_user"])
        if meta["epsilon"] is None:
            ev = d.get("epsilon", d.get("eps"))
            if ev is not None:
                meta["epsilon"] = float(ev)
        t = d.get("t")
        if t is not None and t0 is None:
            t0 = t
        minute = (t - t0) / 60000.0 if t is not None else None
        cur = frozenset(u["rnti"] for u in d.get("users", []) if u.get("rnti", 0) != 0)
        if prev is not None and cur != prev and t is not None:
            events.append((minute, sorted(prev), sorted(cur)))
            guard_until = t + guard_s * 1000.0
        prev = cur
        real = [u for u in d.get("users", [])
                if u.get("rnti", 0) != 0 and max(u.get("csi", [0])) > 1e-7]
        stale = False
        for u in real:
            key = tuple(u["csi"])
            k0, run = last.get(u["rnti"], (None, 0))
            run = run + 1 if key == k0 else 1
            last[u["rnti"]] = (key, run)
            maxrun[u["rnti"]] = max(maxrun.get(u["rnti"], 0), run)
            if stale_n and run > stale_n:
                stale = True
        ok = True
        if minute is not None:
            if tmin is not None and minute < tmin: ok = False
            if tmax is not None and minute > tmax: ok = False
            if t < guard_until: ok = False
        se = int(d.get("swap_enabled", 1))  # 1 for non-A/B logs (field absent)
        pl = d.get("policy")
        pl = None if pl is None else str(pl)
        recs.append((real, stale, ok, se, pl))
    inwin = [r for r in recs if r[2]]
    counts = {}
    for real, _, _, _, _ in inwin:
        counts[len(real)] = counts.get(len(real), 0) + 1
    mu = min_users if min_users is not None else max(counts, default=0)
    kept = [(r, se, pl) for r, st, _, se, pl in inwin if len(r) >= mu and not st]
    slots = [r for r, se, pl in kept]
    swen = np.array([se for r, se, pl in kept], dtype=int)
    pol = [pl for r, se, pl in kept]
    n_stale = sum(1 for r, st, _, _, _ in inwin if len(r) >= mu and st)
    n_on, n_off = int((swen == 1).sum()), int((swen == 0).sum())
    print(f"[{os.path.basename(path)}] records={len(recs)} "
          f"({len(recs)-len(inwin)} outside window/guard)  active-user histogram "
          f"{dict(sorted(counts.items()))}  using >= {mu} users")
    print(f"    kept {len(slots)} slots ({n_stale} stale dropped)  "
          f"swap-on={n_on} swap-off={n_off}  "
          f"longest identical-CSI run per rnti: {maxrun}")
    print(f"    RNTI-set changes (min since start): {len(events)}  "
          + ", ".join(f"{m:.2f}" for m, _, _ in events[:20]) + (" ..." if len(events) > 20 else ""))
    if not slots:
        sys.exit("no usable >= %d-user slots in %s" % (mu, path))
    U = min(len(s) for s in slots)
    ach = np.array([min(u["served"] for u in s[:U]) for s in slots])
    C = np.asarray([[np.asarray(u["csi"], float) for u in s[:U]] for s in slots])
    return dict(U=U, ach=ach, C=C, meta=meta, path=path, swen=swen, pol=pol)


def outage(x):
    xs = np.sort(x)
    return np.arange(1, len(xs) + 1) / len(xs), xs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("swaplogs", nargs="+")
    ap.add_argument("-o", "--out", default=None)
    ap.add_argument("--outdir", default=None)
    ap.add_argument("--baseline-log", default=None,
                    help="log used for best/random fixed (default: first log)")
    ap.add_argument("--min-users", type=int, default=None,
                    help="min active users per slot (default: max seen in the log)")
    ap.add_argument("--tmin", type=float, default=None,
                    help="start of analysis window, minutes since first record")
    ap.add_argument("--tmax", type=float, default=None,
                    help="end of analysis window, minutes since first record")
    ap.add_argument("--reconnect-guard", type=float, default=0.0, metavar="SEC",
                    help="drop SEC seconds after every change of connected RNTIs")
    ap.add_argument("--drop-stale", type=int, default=0, metavar="N",
                    help="drop slots where a user CSI is frozen for > N consecutive records")
    ap.add_argument("--rus-per-user", type=int, default=None)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--best-by", default="mean",
                    help="criterion to pick best fixed: mean (default; highest mean "
                         "weakest-user power), mean-db, "
                         "or p<percent> e.g. p1 / p0.1 (low-tail percentile)")
    ap.add_argument("--restarts", type=int, default=10,
                    help="random restarts of the best-fixed local search")
    ap.add_argument("--brute-force", action="store_true",
                    help="force exhaustive search of best fixed")
    ap.add_argument("--brute-limit", type=int, default=5000,
                    help="enumerate all allocations automatically if there are <= N")
    ap.add_argument("--exact-random-max", type=int, default=500,
                    help="if exhaustive and #allocations <= N, random fixed = average "
                         "over ALL allocations (exact)")
    ap.add_argument("--best-fixed-max-rpu", type=int, default=4,
                    help="plot best fixed only if rus_per_user <= N (default 4)")
    ap.add_argument("--hide-random", action="store_true",
                    help="do not plot the random-fixed baseline")
    ap.add_argument("--hide-measured-off", action="store_true",
                    help="do not plot the measured swap-OFF (operational) baseline")
    ap.add_argument("--no-ab-split", action="store_true",
                    help="ignore swap_enabled; use ALL periods for the swap curve "
                         "(old behaviour — only correct for a non-A/B log)")
    ap.add_argument("--by-policy", action="store_true",
                    help="rotation run: one measured swap curve per applied policy "
                         "(from the first/baseline log), instead of one per epsilon")
    ap.add_argument("--phase-trim", type=int, default=0, metavar="N",
                    help="with --by-policy: drop the first N periods after each policy "
                         "change (re-convergence transient)")
    ap.add_argument("--n-random", type=int, default=100,
                    help="number of random fixed assignments pooled (default 10)")
    ap.add_argument("--xmin", type=float, default=5e-4)
    ap.add_argument("--xmax", type=float, default=0.1)
    ap.add_argument("--label", default=None)
    a = ap.parse_args()

    first = a.swaplogs[0]
    outdir = a.outdir or os.path.join(os.path.dirname(os.path.abspath(first)), "plots")
    os.makedirs(outdir, exist_ok=True)
    stem = re.sub(r"\.jsonl(\.gz)?$", "", os.path.basename(first))
    if a.out:
        a.out = a.out if os.path.dirname(a.out) else os.path.join(outdir, a.out)
    else:
        a.out = os.path.join(outdir, f"{stem}_outage.png")

    runs = [load(p, a.min_users, a.drop_stale, a.tmin, a.tmax, a.reconnect_guard) for p in a.swaplogs]
    runs.sort(key=lambda r: (r["meta"]["epsilon"] is None, r["meta"]["epsilon"] or 0))
    base = load(a.baseline_log, a.min_users, a.drop_stale, a.tmin, a.tmax, a.reconnect_guard) if a.baseline_log else \
        next(r for r in runs if r["path"] == first)

    # --- A/B split -----------------------------------------------------------
    # The swap/WRF curve must use swap-ON periods only: in an A/B run the OFF
    # periods carry the FIXED partition, and mixing them into the applied
    # "swap" curve drags its tail down ~1 dB (under-reporting the gain). The
    # fixed baselines are evaluated on the swap-ON CSI so the comparison is on
    # the same periods, and the swap-OFF periods become a MEASURED operational
    # no-swap curve. For a non-A/B log every period is swap-on -> no change.
    def on_mask(r):
        sw = r.get("swen")
        if a.no_ab_split or sw is None:
            return np.ones(len(r["ach"]), bool)
        return sw == 1
    for r in runs:
        on = on_mask(r)
        r["ach_on"], r["C_on"] = r["ach"][on], r["C"][on]
        sw = r.get("swen")
        r["ach_off"] = r["ach"][sw == 0] if (sw is not None and not a.no_ab_split) else r["ach"][:0]
    base_on = on_mask(base)
    base_ach_off = base["ach_off"] if "ach_off" in base else \
        (base["ach"][base["swen"] == 0] if (base.get("swen") is not None and not a.no_ab_split) else base["ach"][:0])
    has_measured_off = (len(base_ach_off) > 0) and (not a.hide_measured_off)

    U = base["U"]
    C = base["C"][base_on]          # fixed baselines on swap-ON CSI
    R = C.shape[2]
    m = base["meta"]
    if a.rus_per_user is not None:
        rpu, rpu_src = a.rus_per_user, "cli"
    elif m["rus_per_user"]:
        rpu, rpu_src = m["rus_per_user"], "log"
    else:
        rpu, rpu_src = 1, "default"
    if U * rpu > R:
        sys.exit("need U*rus_per_user=%d <= R=%d RUs" % (U * rpu, R))

    db = lambda x: 10 * np.log10(np.maximum(x, EPS))
    score_fn = make_score(a.best_by)
    n_asg = n_assignments(U, R, rpu)
    rng = np.random.default_rng(a.seed)
    # best fixed is only shown when it can be brute-forced (small rus_per_user)
    has_best = rpu <= a.best_fixed_max_rpu
    best_asg, method = None, "not computed (rus_per_user > %d)" % a.best_fixed_max_rpu
    exact_pool = False
    if has_best:
        exhaustive = a.brute_force or n_asg <= a.brute_limit
        if exhaustive:
            asgs = list(all_assignments(U, R, rpu))
            scores = [score_fn(floor_series(C, g)) for g in asgs]
            best_asg = asgs[int(np.argmax(scores))]
            method = f"exhaustive over all {n_asg} allocations"
            exact_pool = n_asg <= a.exact_random_max
        else:
            best_asg = best_fixed(C, U, rpu, score_fn, a.restarts,
                                  np.random.default_rng(a.seed + 1))
            method = f"local search ({n_asg:,} allocations, not enumerated)"
    if exact_pool:
        rand_asgs, rand_label = asgs, f"avg over all {n_asg}"
    else:
        rand_asgs = [random_fixed(U, R, rpu, rng) for _ in range(a.n_random)]
        rand_label = f"avg of {a.n_random}"
    print(f"best fixed: {method}")
    rn_fls = [floor_series(C, g) for g in rand_asgs]
    rn_db = np.concatenate([db(fl) for fl in rn_fls])
    if has_best:
        fx_fl = floor_series(C, best_asg)
        fx_db = db(fx_fl)
        ref_db, ref_name = fx_db, "best-fixed"
    else:
        fx_fl = fx_db = None
        ref_db, ref_name = (rn_db, "random-fixed") if (not a.hide_random) else (None, None)

    check = []
    if has_best:
        def metrics(fl):
            d = db(fl)
            return (10 * np.log10(fl.mean()), d.mean(), np.percentile(d, 1),
                    np.percentile(d, 0.1))
        names = ["mean power (lin, dB)", "mean of dB", "1% outage", "0.1% outage"]
        mb, mr = metrics(fx_fl), np.array([metrics(fl) for fl in rn_fls])
        check = ["criterion check: best fixed vs the random fixed draws (higher = better)"]
        for k, nm in enumerate(names):
            check.append(f"  {nm:22s} best-fixed={mb[k]:8.3f}   random avg={mr[:, k].mean():8.3f}"
                         f"   best random={mr[:, k].max():8.3f}   draws beating best-fixed="
                         f"{int((mr[:, k] > mb[k]).sum())}/{len(rn_fls)}")
        print("\n".join(check))

    plt.rcParams.update({"font.family": "serif", "mathtext.fontset": "stix",
                         "xtick.direction": "in", "ytick.direction": "in",
                         "xtick.top": True, "ytick.right": True})
    # swap_db entries: (label, sdb, color, marker, phase) — one per curve.
    swap_db = []
    if a.by_policy:
        # one MEASURED curve per applied policy, from the baseline rotation log.
        # swap-enabled periods of each policy, past the per-phase transient.
        polarr = np.array(base["pol"], dtype=object)
        swen = base.get("swen")
        swen = np.ones(len(polarr), int) if swen is None else swen
        n = len(polarr)
        runlen = np.full(n, -1)
        for i in range(n):
            if swen[i] == 1 and polarr[i] is not None:
                runlen[i] = runlen[i - 1] + 1 if (i > 0 and swen[i - 1] == 1
                                                  and polarr[i - 1] == polarr[i]) else 0
        age_ok = runlen >= a.phase_trim
        pols = sorted({p for p, s in zip(polarr, swen)
                       if s == 1 and p is not None
                       and str(p).lower() not in ("none", "off", "fixed")})
        pcol = ["tab:blue", "tab:orange", "tab:brown", "tab:cyan", "tab:olive", "tab:pink"]
        pmrk = ["o", "s", "^", "D", "v", "P"]
        for k, p in enumerate(pols):
            mask = (swen == 1) & age_ok & np.array([x == p for x in polarr])
            if not mask.any():
                continue
            swap_db.append((p.upper(), db(base["ach"][mask]),
                            pcol[k % len(pcol)], pmrk[k % len(pmrk)], (k + 0.5) / max(len(pols), 1)))
    else:
        for r in runs:
            e = r["meta"]["epsilon"]
            pol = (r["meta"]["policy"] or "WRF").upper()
            ek = int(round(e)) if e is not None else None
            lab = f"{pol}  $\\epsilon$={e:g}" if e is not None else f"{pol}"
            swap_db.append((lab, db(r["ach_on"]), "tab:blue",
                            WRF_MARK.get(ek, "o"), WRF_PHASE.get(ek, 0.3)))

    xmin = max(1.0 / min(len(s) for _, s, *_ in swap_db), a.xmin)
    xmax = a.xmax

    def marks(n, phase, k=7):
        lo, hi = max(1.0, xmin * n), max(2.0, xmax * n)
        pos = lo * (hi / lo) ** ((np.arange(k) + phase) / k)
        return sorted(set(np.clip(pos.astype(int) - 1, 0, n - 1)))

    fig, ax = plt.subplots(figsize=(9.5, 5.4))
    curves = []
    for lab, sdb, color, marker, phase in swap_db:
        p, x = outage(sdb)
        ax.semilogx(p, x, color=color, lw=2.2, marker=marker,
                    mfc="none", ms=8, mew=1.8,
                    markevery=marks(len(sdb), phase), label=lab)
        curves.append((p, x))
    if has_best:
        p, x = outage(fx_db)
        ax.semilogx(p, x, color="red", lw=2.2,
                    label="no swap  (best fixed)" if a.best_by == "mean"
                    else f"no swap  (best fixed, by {a.best_by})")
        curves.append((p, x))
    if has_measured_off:
        p, x = outage(db(base_ach_off))
        ax.semilogx(p, x, color="tab:green", lw=2.0, ls="--",
                    label="no swap  (operational, measured OTA)")
        curves.append((p, x))
    if (not a.hide_random):
        p, x = outage(rn_db)
        ax.semilogx(p, x, color="tab:purple", lw=2.0, ls="-.",
                    label="no swap  (random fixed)")
        curves.append((p, x))

    ax.set_xlim(xmin, xmax)
    vis = np.concatenate([x[(p >= xmin) & (p <= xmax)] for p, x in curves])
    pad = 0.06 * (vis.max() - vis.min())
    ax.set_ylim(vis.min() - pad, vis.max() + pad)

    # gain arrows: reference no-swap curve -> highest swap curve at 1 % and 0.1 % outage
    gains = []
    for pout in ((0.01, 0.001) if ref_db is not None else ()):
        gf = np.percentile(ref_db, pout * 100)
        per = [(lab, np.percentile(s, pout * 100)) for lab, s, *_ in swap_db]
        e_best, gs = max(per, key=lambda t: t[1])
        gains.append((pout, gf, per, gs - gf))
        if xmin <= pout <= xmax:
            ax.annotate("", xy=(pout, gs), xytext=(pout, gf),
                        arrowprops=dict(arrowstyle="<|-|>", color="k", lw=1.6,
                                        shrinkA=0, shrinkB=0))
            ax.text(pout * 1.12, (gs + gf) / 2, f"{gs - gf:+.2f} dB",
                    fontsize=11, va="center", ha="left",
                    bbox=dict(fc="white", ec="none", alpha=0.85, pad=1.5))

    ax.set_xlabel("outage probability  $P(\\Gamma_{min} < \\Gamma_{th})$", fontsize=14)
    ax.set_ylabel("weakest-user power threshold  $\\Gamma_{th}$  (dB)", fontsize=14)
    ax.set_title(f"Weakest-user outage: {U} Users, {rpu} RBG/user"
                 + (" (by policy)" if a.by_policy else ""), fontsize=12.5)
    ax.grid(alpha=0.3, which="both")
    ax.legend(fontsize=11, loc="lower right")
    fig.tight_layout()
    fig.savefig(a.out, dpi=140)
    plt.close(fig)

    txt = a.out.rsplit(".", 1)[0] + ".txt"
    with open(txt, "w") as f:
        f.write(f"weakest-user outage — {a.label or os.path.basename(first)}\n"
                f"users={U} RUs={R} rus_per_user={rpu} (from {rpu_src})\n"
                f"baselines from: {base['path']}\n"
                f"swap curve: swap-ON periods only"
                + ("" if not a.no_ab_split else " (A/B split DISABLED via --no-ab-split)")
                + (f"\nby-policy: one curve per applied policy (phase-trim={a.phase_trim} periods)"
                   if a.by_policy else "") + "\n")
        if has_measured_off:
            f.write(f"measured operational (swap-OFF): "
                    f"1%={np.percentile(db(base_ach_off),1):.2f} dB  "
                    f"0.1%={np.percentile(db(base_ach_off),0.1):.2f} dB  "
                    f"({len(base_ach_off)} periods)\n")
        if has_best:
            f.write(f"best fixed (by {a.best_by}): user->RUs {best_asg}\n"
                    + "\n".join(check) + "\n\n"
                    f"best fixed found by: {method}\n")
        else:
            f.write(f"best fixed: not plotted (rus_per_user={rpu} > "
                    f"{a.best_fixed_max_rpu}; cannot be brute-forced). "
                    + ("Gains are vs random fixed.\n\n" if (not a.hide_random)
                       else "No gain arrows (no reference curve).\n\n"))
        f.write(f"random fixed: {rand_label} (seed {a.seed})\n"
                + ("".join(f"    {g}\n" for g in rand_asgs) if len(rand_asgs) <= 30 else "")
                + "\n")
        for pout, gf, per, g in gains:
            f.write(f"Pout={pout:.1%}: {ref_name}={gf:.2f} dB  random="
                    f"{np.percentile(rn_db, pout*100):.2f} dB"
                    + (f"  operational(measured)={np.percentile(db(base_ach_off), pout*100):.2f} dB"
                       if has_measured_off else "") + "\n")
            for lab, gs in per:
                f.write(f"    {lab}: {gs:.2f} dB   gain vs {ref_name}={gs-gf:+.2f} dB\n")
        f.write("mean floor: "
                + (f"{ref_name}={ref_db.mean():.2f}  " if ref_db is not None else "")
                + "  ".join(f"{lab}:{s.mean():.2f}" for lab, s, *_ in swap_db) + "\n")
    for pout, gf, per, g in gains:
        print(f"Pout={pout:.1%}: {ref_name}={gf:.2f}  " +
              "  ".join(f"{lab}:{gs:.2f} ({gs-gf:+.2f})" for lab, gs in per))
    print("wrote", a.out, "and", txt)


if __name__ == "__main__":
    main()