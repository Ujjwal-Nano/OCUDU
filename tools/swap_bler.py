#!/usr/bin/env python3
"""swap_bler.py — measured first-transmission DL BLER for a swap run.

Reads the per-TB DL HARQ-ACK log (dl_harq.jsonl) and, with the per-RU scheduler
log (swap.jsonl), joins them BY WALL-CLOCK t (epoch-ms), NOT by slot, to label
every TB with its user, that user's WEAKEST allocated-RBG gain that period, and
the policy. The DL HARQ slot stream is non-monotonic at SFN-wrap boundaries
(out-of-order per-UE ACKs around the 20480 wrap), so an independent per-log slot
unwrap desynchronises the two logs by one wrap (~10 s) and silently reverses the
A/B sign. Wall-clock t is monotonic and shared, so it joins robustly. (Slot is
still used, policy-independently, for the full-band channel-match cross-check.)

METHODOLOGY (updated):
  * First transmission only  -> keep nof_retxs == 0. Retransmission NACKs are a
    different quantity (residual BLER) and 4x-inflate a naive count.
  * DTX excluded from the ratio -> status==2 (UCI not decoded) is a feedback
    miss, NOT a PDSCH decode failure. Counting it as NACK biases BLER pessimistic.
  * Decode quantity = WEAKEST allocated-RBG gain, min(csi[ru] for ru in rus),
    NOT aggregate served power. One TB is coded across the user's RBGs at one
    MCS, so the worst RBG governs decoding (effective SINR -> its notch limit).

BACKWARD COMPAT: old logs {slot,rnti,ack,tbs} have no nof_retxs/status. Then the
tool cannot separate first-tx or DTX; it falls back to count(ack==0)/count(all)
and prints a warning so the number is not mistaken for clean first-tx BLER.

IGNORE-POLICY (identical to swap_currency.py / the CSI tools):
  * off/phantom users (rnti==0 or no csi) dropped per period,
  * periods with < min_users connected dropped entirely (reconnection guard),
  * --phase-trim N drops TBs in the first N periods after each policy/swap_enabled
    change (post-toggle re-convergence transient; same name/semantics as currency),
  * weakest-user / outage stats use only fully-connected periods.

  Panel 1  Per-user first-tx DL BLER (+ overall).
  Panel 2  BLER vs weakest-RBG gain (pooled curve + thin per-user lines so a
           per-phone horizontal offset is visible -> whether pooling is valid).
  Panel 3  - multi-policy / swap toggling: weakest-user first-tx BLER per phase
             (off vs swap) -> the measured A/B reliability result.
           - single policy: weakest-RBG-gain outage CCDF with a decode-threshold
             line -> the reliability twin of the Gamma_min fairness plot.

Usage:
  swap_bler.py <dl_harq.jsonl> --swap <swap.jsonl> -o out.png
               [--sessions ue_sessions.json] [--mcs 10] [--rbs-per-ru 8]
               [--n-prb 104] [--min-users 4] [--rus-per-user R] [--phase-trim N]
               [--bler-targets 0.10,0.01] [--mobile] [--speed V]
               [--label NAME] [--note "..."]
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
      "xtick.top": True, "ytick.right": True, "axes.titlesize": 11,
      "axes.labelsize": 11, "xtick.labelsize": 9, "ytick.labelsize": 9,
      "legend.fontsize": 8, "figure.dpi": 120}
try:
    import matplotlib.font_manager as _fm
    if any("STIX" in f.name for f in _fm.fontManager.ttflist):
        RC.update({"font.family": "STIXGeneral", "mathtext.fontset": "stix"})
except Exception:
    pass

# gain grid (dB). weakest-RBG linear csi ~1e-3..4e-2 -> ~ -30..-14 dB.
CEN_GRID = np.arange(-45, 0.0001, 1.0)


CSI_FLOOR = 1e-7            # phantom-user CSI threshold (pipeline convention)
DEFAULT_MIN_USERS = 4


def add_filter_args(ap):
    """Canonical ignore-policy flags — SAME spelling/semantics as the rest of the
    pipeline (plot_outage / swap_currency), so a run can be filtered identically."""
    ap.add_argument("--min-users", type=int, default=DEFAULT_MIN_USERS,
                    help="keep periods with >= this many connected users "
                         "(default %d; 0 = max seen)" % DEFAULT_MIN_USERS)
    ap.add_argument("--reconnect-guard", type=float, default=0.0, metavar="SEC",
                    help="drop SEC seconds after every change of the connected-RNTI set")
    ap.add_argument("--drop-stale", type=int, default=0, metavar="N",
                    help="drop periods where a user's CSI is frozen > N consecutive records")
    ap.add_argument("--phase-trim", type=int, default=0, metavar="N",
                    help="drop TBs in the first N periods after each policy/swap_enabled change")
    ap.add_argument("--tmin", type=float, default=None, help="window start, minutes since first record")
    ap.add_argument("--tmax", type=float, default=None, help="window end, minutes since first record")
    return ap


def filter_summary(meta):
    f = meta.get("filters", {})
    return ("filters: min_users=%s  reconnect_guard=%.1fs  drop_stale=%s  "
            "tmin=%s  tmax=%s  csi_floor=%g"
            % (f.get("min_users"), f.get("reconnect_guard_s", 0.0), f.get("drop_stale", 0),
               f.get("tmin"), f.get("tmax"), f.get("csi_floor", CSI_FLOOR)))


def load_swap(path, min_users=DEFAULT_MIN_USERS, stale_n=0, guard_s=0.0,
              tmin=None, tmax=None, rpu_arg=None):
    """Self-contained canonical loader + ignore-policy. Returns per-period:
    unwrapped slot, served matrix, WEAKEST-RBG-gain matrix, policy, swap_enabled,
    fully-connected flag, phase index; plus rnti->u map and meta. Filters match
    the rest of the pipeline: phantom (rnti!=0 & max(csi)>CSI_FLOOR), reconnect
    guard (drop guard_s s after the connected-RNTI set changes), drop-stale
    (frozen CSI > stale_n records), time window, min_users."""
    recs = []
    pols = {}; eps = None; rpu = rpu_arg
    last = {}; t0 = None; prev = None; guard_until = -1.0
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
        if p is not None: pols[str(p)] = pols.get(str(p), 0) + 1
        t = d.get("t")
        if t is not None and t0 is None: t0 = t
        minute = (t - t0) / 60000.0 if (t is not None and t0 is not None) else None
        cur = frozenset(u["rnti"] for u in d.get("users", []) if u.get("rnti", 0) != 0)
        if prev is not None and cur != prev and t is not None:
            guard_until = t + guard_s * 1000.0
        prev = cur
        real = [u for u in d.get("users", [])
                if u.get("rnti", 0) != 0 and max(u.get("csi", [0])) > CSI_FLOOR]
        stale = False
        for u in real:
            key = tuple(u["csi"]); k0, run = last.get(u["rnti"], (None, 0))
            run = run + 1 if key == k0 else 1
            last[u["rnti"]] = (key, run)
            if stale_n and run > stale_n: stale = True
        ok = True
        if minute is not None:
            if tmin is not None and minute < tmin: ok = False
            if tmax is not None and minute > tmax: ok = False
        if t is not None and t < guard_until: ok = False
        recs.append(dict(real=real, stale=stale, ok=ok,
                         se=int(d.get("swap_enabled", 1)),
                         pol=(None if p is None else str(p)),
                         t=(float(t) if t is not None else None),
                         slot=int(d.get("slot", 0))))
    inwin = [r for r in recs if r["ok"]]
    if not inwin:
        sys.exit("swap_bler: no in-window records in %s" % path)
    counts = {}
    for r in inwin:
        counts[len(r["real"])] = counts.get(len(r["real"]), 0) + 1
    mu = min_users if min_users else max(counts, default=0)   # 0/None -> max seen
    kept = [r for r in inwin if len(r["real"]) >= mu and not r["stale"]]
    if not kept:
        sys.exit("swap_bler: no usable >= %d-user records in %s" % (mu, path))
    U = min(len(r["real"]) for r in kept)
    R = max(len(u["csi"]) for r in kept for u in r["real"][:U])
    if rpu in (None, 0): rpu = max(1, R // U)
    n = len(kept)
    served = np.zeros((n, U)); wrbg = np.zeros((n, U))
    fbw = np.full((n, U), np.nan); fbmean = np.full((n, U), np.nan)  # full-band (policy-indep)
    pol = []; swen = np.zeros(n, int); rnti2u = {}; per_r2u = []
    T = []
    for i, r in enumerate(kept):
        r2u = {}
        for u, e in enumerate(r["real"][:U]):
            csi = np.asarray(e["csi"], float)
            rus = [rb for rb in (e.get("rus") or []) if 0 <= rb < len(csi)]
            served[i, u] = e.get("served", float(sum(csi[rb] for rb in rus)) if rus else 0.0)
            wrbg[i, u] = float(min(csi[rb] for rb in rus)) if rus else float(csi.min())
            val = csi[csi > CSI_FLOOR]       # ALL RUs = the measured channel, not the allocated slice
            if val.size:
                fbw[i, u] = float(val.min()); fbmean[i, u] = float(val.mean())
            rnti2u[int(e["rnti"])] = u
            r2u[int(e["rnti"])] = u          # period-local map (robust to RNTI reuse at reconnection)
        per_r2u.append(r2u)
        pol.append(r["pol"]); swen[i] = r["se"]
        T.append(r["t"] if r["t"] is not None else float(i))
    phase_idx = np.zeros(n, int); prev_ph = None; k = 0
    for i in range(n):
        ph = (pol[i], int(swen[i]))
        if ph != prev_ph: k = 0; prev_ph = ph
        else: k += 1
        phase_idx[i] = k
    conn = np.array([(served[i] > 1e-6).all() for i in range(n)])
    T = np.array(T, float); dt = np.diff(T); goodp = dt[dt > 0]
    per = float(np.median(goodp)) if len(goodp) else 20.0
    meta = dict(U=U, R=R, rpu=int(rpu), epsilon=eps, policies=pols, per=per,
                filters=dict(min_users=mu, reconnect_guard_s=guard_s, drop_stale=stale_n,
                             tmin=tmin, tmax=tmax, csi_floor=CSI_FLOOR))
    return (T, served, wrbg, np.array(pol, object), swen, conn, phase_idx, rnti2u,
            per_r2u, fbw, fbmean, meta)


def channel_match(fbw, fbmean, wrbg, swen, conn, phase_idx, trim, U):
    """CROSS-CHECK: did each user see the SAME channel in OFF and WRF phases, and
    where did the swap PLACE it?

    [4] uses the full-band per-user CSI (ALL RUs, policy-INDEPENDENT) split by the
    exact A/B phase of each slot: if a user's channel matches across phases, a BLER
    gap is a POLICY effect, not a channel confound.
    [5] uses the ALLOCATED weakest RBG (min over the user's served RUs = the swap's
    CHOICE, on decision-time CSI, policy-DEPENDENT): contrast with [4] to see whether
    a decision-time placement gain survived to transmission (CSI staleness) or not.

      mean  = full-band average gain (overall channel level)
      wP10/P5/P1 = low tail of the per-slot weakest RBG (the decode-relevant notch)
      KS = max CDF gap between the two phases' distributions (0 = identical)
    """
    keep = conn & (phase_idx >= trim)
    off = keep & (swen == 0); on = keep & (swen == 1)

    def q(x):
        x = x[np.isfinite(x) & (x > EPS)]
        if x.size == 0:
            return None
        xd = 10.0 * np.log10(x)
        return dict(n=int(x.size), mean=float(xd.mean()), vals=np.sort(xd),
                    p10=float(np.percentile(xd, 10)), p5=float(np.percentile(xd, 5)),
                    p1=float(np.percentile(xd, 1)))

    def ks(a, b):
        if not a or not b:
            return None
        lo = min(a["vals"][0], b["vals"][0]); hi = max(a["vals"][-1], b["vals"][-1])
        g = np.linspace(lo, hi, 400)
        ca = np.searchsorted(a["vals"], g) / a["n"]
        cb = np.searchsorted(b["vals"], g) / b["n"]
        return float(np.max(np.abs(ca - cb)))

    rows = []
    for u in range(U):
        o, w = q(fbw[off, u]), q(fbw[on, u])
        om, wm = q(fbmean[off, u]), q(fbmean[on, u])
        ao, aw = q(wrbg[off, u]), q(wrbg[on, u])      # allocated weakest = swap's choice
        rows.append(dict(u=u, off=o, wrf=w, offm=om, wrfm=wm, ks=ks(o, w),
                         aoff=ao, awrf=aw, aks=ks(ao, aw)))
    return dict(rows=rows, n_off=int(off.sum()), n_on=int(on.sum()))


def analyse(dl_path, T_sw, served, wrbg, pol_sw, swen, per_r2u, U, grid,
            phase_idx, trim=0):
    """Stream dl_harq, join to the active swap period by WALL-CLOCK t, accumulate
    FIRST-TX / DTX-excluded BLER stats keyed on weakest-RBG gain.

    NB: join is by epoch-ms t, NOT by slot. The DL HARQ slot stream is non-monotonic
    at SFN wrap boundaries (out-of-order per-UE ACKs), so an independent slot-unwrap
    here desynchronises from the swap-log clock by a full wrap and scrambles the A/B
    phase labels. t is a shared clock and is robust. User is resolved per-period
    (per_r2u) so RNTI reuse across a reconnection cannot cross-wire users. TBs within
    the first `trim` periods of a phase are dropped."""
    nb = len(grid) - 1
    tot = np.zeros(U); nk = np.zeros(U)                         # per user (first-tx)
    wtot = np.zeros(nb); wnk = np.zeros(nb)                     # pooled gain->BLER
    wtot_u = np.zeros((U, nb)); wnk_u = np.zeros((U, nb))       # per-user gain->BLER
    ptot = {}; pnk = {}                                         # per phase (power-weakest user)
    otot = {}; onk = {}                                         # per phase (OVERALL, all users)
    uptot = np.zeros((U, 2)); upnk = np.zeros((U, 2))           # per (user, phase): col0=off col1=on
    overall_tot = overall_nk = 0
    c_total = c_firsttx = c_retx = c_dtx = c_trans = c_nojoin = 0
    has_newschema = False
    weak_of = served.argmin(axis=1)                            # weakest user (by served/Gamma_min)
    j = 0; P = len(T_sw)
    for ln in open(dl_path):
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        r = d.get("rnti"); ack = d.get("ack"); tb_t = d.get("t")
        if r is None or ack is None or tb_t is None:
            continue
        c_total += 1
        nr = d.get("nof_retxs"); st = d.get("status")
        if nr is not None or st is not None:
            has_newschema = True
        # first-tx filter (only when the field exists)
        if nr is not None and nr != 0:
            c_retx += 1
            continue
        c_firsttx += 1
        # DTX handling
        if st is not None:
            if st == 2:
                c_dtx += 1
                continue
            nack = (st == 0)
        else:
            nack = (ack == 0)      # old-schema fallback
        # JOIN by wall-clock t (robust to the non-monotonic DL slot stream at SFN wraps)
        tb_t = float(tb_t)
        while j + 1 < P and T_sw[j + 1] <= tb_t:
            j += 1
        u = per_r2u[j].get(int(r))       # period-local rnti->u (robust to RNTI reuse)
        if u is None:
            c_nojoin += 1
            continue
        if phase_idx[j] < trim:          # post-toggle re-convergence transient
            c_trans += 1
            continue
        overall_tot += 1; overall_nk += nack
        tot[u] += 1; nk[u] += nack
        g = wrbg[j, u]
        if g > 1e-9:
            b = int(np.digitize(10 * np.log10(g), grid) - 1)
            if 0 <= b < nb:
                wtot[b] += 1; wnk[b] += nack
                wtot_u[u, b] += 1; wnk_u[u, b] += nack
        on = int(swen[j])                                  # 1 = swap on, 0 = off
        ph = (pol_sw[j] or "?") if on else "off"
        otot[ph] = otot.get(ph, 0) + 1                      # overall per phase
        onk[ph] = onk.get(ph, 0) + nack
        uptot[u, on] += 1                                   # per-user per phase
        upnk[u, on] += nack
        if u == weak_of[j]:                                # power-weakest per phase (kept)
            ptot[ph] = ptot.get(ph, 0) + 1
            pnk[ph] = pnk.get(ph, 0) + nack
    counts = dict(total=c_total, firsttx=c_firsttx, retx=c_retx, dtx=c_dtx,
                  trans=c_trans, nojoin=c_nojoin, newschema=has_newschema)
    return dict(tot=tot, nk=nk, wtot=wtot, wnk=wnk, wtot_u=wtot_u, wnk_u=wnk_u,
                ptot=ptot, pnk=pnk, otot=otot, onk=onk, uptot=uptot, upnk=upnk,
                counts=counts, overall=(overall_nk / max(overall_tot, 1), overall_tot))


def gain_threshold(grid, wtot, wnk, target, min_n=30):
    """Invert the pooled (isotonic-decreasing) gain->BLER curve: the weakest-RBG
    gain (dB) at which BLER crosses `target`."""
    cen = 0.5 * (grid[:-1] + grid[1:])
    m = wtot >= min_n
    if m.sum() < 3:
        return None
    x = cen[m]; y = wnk[m] / wtot[m]
    # PAVA isotonic-decreasing in gain
    yy = y[::-1].copy(); w = np.ones_like(yy); i = 0
    while i < len(yy) - 1:
        if yy[i] > yy[i + 1]:
            nv = (yy[i] * w[i] + yy[i + 1] * w[i + 1]) / (w[i] + w[i + 1])
            yy[i] = yy[i + 1] = nv; w[i] = w[i + 1] = w[i] + w[i + 1]; i = max(i - 1, 0)
        else:
            i += 1
    ym = yy[::-1]
    if target < ym.min() or target > ym.max():
        return None
    order = np.argsort(ym)
    return float(np.interp(target, ym[order], x[order]))


def user_labels(U, rnti2u, sessions_path):
    lab = {u: "u%d" % u for u in range(U)}
    if not sessions_path or not os.path.exists(sessions_path):
        return lab
    try:
        s = json.load(open(sessions_path))
        s = s.get("users", s) if isinstance(s, dict) else s
        r2imsi = {}
        for imsi, v in s.items():
            rntis = v.get("rntis", v) if isinstance(v, dict) else v
            if isinstance(rntis, dict): rntis = rntis.keys()
            for rr in rntis:
                try: r2imsi[int(rr)] = str(imsi)
                except (ValueError, TypeError): pass
        byu = {}
        for rn, u in rnti2u.items():
            im = r2imsi.get(int(rn))
            if im: byu.setdefault(u, {})[im] = byu.get(u, {}).get(im, 0) + 1
        for u, c in byu.items():
            im = max(c, key=c.get)
            lab[u] = im[-4:] if im.isdigit() else im
    except Exception:
        pass
    return lab


def build_config(meta, cfg):
    occ = None
    if cfg.get("rbs_per_ru") and cfg.get("n_prb"):
        occ = 100.0 * meta["U"] * meta["rpu"] * cfg["rbs_per_ru"] / cfg["n_prb"]
    polstr = ",".join("%s:%d" % (k, v) for k, v in sorted(meta["policies"].items())) or "n/a"
    return dict(label=cfg.get("label") or "", note=cfg.get("note") or "",
                mcs=cfg.get("mcs"), users=meta["U"], rbgs=meta["R"],
                rus_per_user=meta["rpu"], rbs_per_ru=cfg.get("rbs_per_ru"),
                n_prb=cfg.get("n_prb"), occupancy_pct=occ,
                swap_period_ms=meta["per"], policy=polstr, epsilon=meta["epsilon"],
                mobility=("mobile" if cfg.get("mobile") else "static"),
                speed=cfg.get("speed"),
                filters=filter_summary(meta))


def config_lines(cf):
    v = lambda x, f="%s": ("n/a" if x is None else (f % x))
    return [
        "MCS=%s  users=%d  RBGs=%d  rus_per_user=%d  rbs_per_ru=%s  N_PRB=%s  occupancy=%s"
        % (v(cf["mcs"]), cf["users"], cf["rbgs"], cf["rus_per_user"],
           v(cf["rbs_per_ru"]), v(cf["n_prb"]), v(cf["occupancy_pct"], "%.0f%%")),
        "swap_period=%.0f ms  policy(count)=%s  epsilon=%s  mobility=%s  speed=%s"
        % (cf["swap_period_ms"], cf["policy"], v(cf["epsilon"]), cf["mobility"], v(cf["speed"])),
        cf.get("filters", ""),
    ]


def ccdf(x):
    xs = np.sort(np.asarray(x, float))
    y = 1.0 - np.arange(len(xs)) / max(len(xs), 1)   # P(X > xs)  (so P(X<=) complement)
    return xs, y


def write_sidecar(path, cf, res, lab, U, thr, grid):
    c = res["counts"]
    L = ["swap_bler — %s" % (cf["label"] or os.path.basename(path))]
    if cf["note"]: L.append("note: %s" % cf["note"])
    L.append("")
    L.append("## config (for cross-run comparison)")
    L += ["  " + s for s in config_lines(cf)]
    L.append("")
    L.append("## [0] TB accounting")
    if not c["newschema"]:
        L.append("  WARNING: old-schema log (no nof_retxs/status) — cannot separate")
        L.append("           first-tx or DTX. Numbers below are count(ack==0)/count(all).")
    L.append("  %d TBs total | %d first-tx | %d retx (excl) | %d DTX (excl) | %d transient (excl) | %d unjoined"
             % (c["total"], c["firsttx"], c["retx"], c["dtx"], c["trans"], c["nojoin"]))
    L.append("")
    L.append("## [1] per-user first-tx DL BLER")
    ov, ovn = res["overall"]
    L.append("  overall BLER = %.2f%%  (%d first-tx TBs)" % (100 * ov, ovn))
    for u in range(U):
        t = res["tot"][u]
        if t:
            L.append("  %-8s BLER = %6.2f%%  (%d TBs)" % (lab[u], 100 * res["nk"][u] / t, int(t)))
    L.append("")
    # headline: does swap lift it? OVERALL + PER-USER, OFF (fixed) vs WRF (swap).
    ot = res.get("otot", {})
    if sum(1 for k in ot if k != "off") and ot.get("off", 0):
        onk_ = res["onk"]
        offn = ot.get("off", 0); offb = 100 * onk_.get("off", 0) / max(offn, 1)
        onn = sum(v for k, v in ot.items() if k != "off")
        onb = 100 * sum(onk_[k] for k in ot if k != "off") / max(onn, 1)
        L.append("## [1b] first-tx BLER per phase — OFF (fixed) vs WRF (swap)   [+delta = swap lifts it]")
        L.append("  OVERALL    OFF %6.2f%% (%d)  |  WRF %6.2f%% (%d)   delta %+6.2f pp"
                 % (offb, offn, onb, onn, offb - onb))
        up = res["uptot"]; un = res["upnk"]
        for u in range(U):
            no, non = up[u, 0], up[u, 1]
            if no or non:
                bo = 100 * un[u, 0] / max(no, 1); bn = 100 * un[u, 1] / max(non, 1)
                L.append("  %-8s   OFF %6.2f%% (%d)  |  WRF %6.2f%% (%d)   delta %+6.2f pp"
                         % (lab[u], bo, int(no), bn, int(non), bo - bn))
        L.append("")
    cm = res.get("chan")
    if cm:
        L.append("## [4] CROSS-CHECK: per-user channel OFF vs WRF  (full-band CSI, policy-independent, by slot)")
        L.append("  periods used:  OFF %d   WRF %d    [if a user's channel matches, its BLER gap is the policy]"
                 % (cm["n_off"], cm["n_on"]))
        L.append("  mean=full-band avg gain (dB); wP10/P5/P1=weakest-RBG low tail (dB); KS=0 means identical channel")
        for r in cm["rows"]:
            o, w, om, wm = r["off"], r["wrf"], r["offm"], r["wrfm"]
            if o and w and om and wm:
                L.append("  %-8s OFF mean%6.2f wP10%6.2f wP5%6.2f wP1%6.2f | "
                         "WRF mean%6.2f wP10%6.2f wP5%6.2f wP1%6.2f | Δmean%+5.2f dB  KS %.3f"
                         % (lab[r["u"]], om["mean"], o["p10"], o["p5"], o["p1"],
                            wm["mean"], w["p10"], w["p5"], w["p1"],
                            om["mean"] - wm["mean"], r["ks"]))
        L.append("")
        L.append("## [5] allocated weakest-RBG — the swap's CHOICE vs the fixed partition, OFF vs WRF")
        L.append("  OFF=fixed partition's worst allocated RBG; WRF=swap's worst allocated RBG (dB).")
        L.append("  Δmean = OFF - WRF (negative = WRF allocates a better worst RBG, as the swap intends).")
        L.append("  With the channel matched in [4], the per-user BLER change in [1b] is the policy effect:")
        L.append("  a better WRF allocation here should coincide with lower WRF BLER for a cliff user.")
        for r in cm["rows"]:
            ao, aw = r["aoff"], r["awrf"]
            if ao and aw:
                L.append("  %-8s OFF mean%6.2f p10%6.2f p5%6.2f p1%6.2f | "
                         "WRF mean%6.2f p10%6.2f p5%6.2f p1%6.2f | Δmean%+5.2f dB  KS %.3f"
                         % (lab[r["u"]], ao["mean"], ao["p10"], ao["p5"], ao["p1"],
                            aw["mean"], aw["p10"], aw["p5"], aw["p1"],
                            ao["mean"] - aw["mean"], r["aks"]))
        L.append("")
    L.append("## [2] first-tx BLER vs weakest-RBG gain (pooled, bins >=30 TBs)")
    cen = 0.5 * (grid[:-1] + grid[1:])
    for b in range(len(res["wtot"])):
        if res["wtot"][b] >= 30:
            L.append("  %6.1f dB : BLER %6.2f%%  (%d TBs)"
                     % (cen[b], 100 * res["wnk"][b] / res["wtot"][b], int(res["wtot"][b])))
    L.append("")
    if len(res["ptot"]) > 1:
        L.append("## [3] measured WEAKEST-USER first-tx BLER per phase (off vs swap)")
        for pl in sorted(res["ptot"]):
            t = res["ptot"][pl]
            L.append("  %-8s weakest-user BLER = %6.2f%%  (%d TBs)"
                     % (pl, 100 * res["pnk"][pl] / max(t, 1), t))
    else:
        L.append("## [3] weakest-RBG-gain decode threshold (single policy)")
        if thr:
            for tgt, g in thr:
                L.append("  BLER=%4.1f%% at weakest-RBG gain = %.2f dB" % (100 * tgt, g)
                         if g is not None else
                         "  BLER=%4.1f%% : outside measured gain range" % (100 * tgt))
        else:
            L.append("  (insufficient data to invert the gain->BLER curve)")
    txt = "\n".join(L) + "\n"
    open(path, "w").write(txt)
    return txt


def make_figure(out, cf, res, lab, U, thr, grid, wrbg, conn, swen, pol_sw):
    cen = 0.5 * (grid[:-1] + grid[1:])
    with plt.rc_context(RC):
        fig, ax = plt.subplots(1, 3, figsize=(13.5, 4.6))

        # (1) per-user first-tx BLER
        a = ax[0]
        us = [u for u in range(U) if res["tot"][u] > 0]
        bl = [100 * res["nk"][u] / res["tot"][u] for u in us]
        a.bar(range(len(us)), bl, color="tab:blue")
        for i, b in enumerate(bl):
            a.text(i, b + 0.3, "%.1f" % b, ha="center", fontsize=8)
        a.axhline(100 * res["overall"][0], ls="--", color="0.3",
                  label="overall %.2f%%" % (100 * res["overall"][0]))
        a.set_xticks(range(len(us))); a.set_xticklabels([lab[u] for u in us])
        a.set_ylabel("first-tx DL BLER (%)")
        a.set_title("(1) Per-user first-tx BLER"); a.legend()

        # (2) BLER vs weakest-RBG gain: pooled + thin per-user (offset check)
        a = ax[1]
        for u in range(U):
            mu = res["wtot_u"][u] >= 20
            if mu.sum() >= 2:
                a.plot(cen[mu], 100 * res["wnk_u"][u][mu] / res["wtot_u"][u][mu],
                       "-", lw=0.8, alpha=0.6, label=lab[u])
        m = res["wtot"] >= 30
        if m.sum() >= 2:
            a.plot(cen[m], 100 * res["wnk"][m] / res["wtot"][m], "o-",
                   color="k", lw=1.8, label="pooled")
        a.set_xlabel("weakest-RBG gain (dB)")
        a.set_ylabel("first-tx DL BLER (%)")
        a.set_title("(2) BLER vs weakest-RBG gain")
        a.legend(fontsize=7)

        # (3) A/B per phase, or outage CCDF with decode threshold
        a = ax[2]
        if len(res["ptot"]) > 1:
            # per-user OFF (fixed) vs WRF (swap) + overall — "does swap lift it?"
            up = res["uptot"]; un = res["upnk"]; ot = res["otot"]; onk = res["onk"]
            us = [u for u in range(U) if (up[u, 0] + up[u, 1]) > 0]
            off_b = [100 * un[u, 0] / max(up[u, 0], 1) for u in us]
            on_b = [100 * un[u, 1] / max(up[u, 1], 1) for u in us]
            offn = ot.get("off", 0); onn = sum(v for k, v in ot.items() if k != "off")
            off_b.append(100 * onk.get("off", 0) / max(offn, 1))
            on_b.append(100 * sum(onk[k] for k in ot if k != "off") / max(onn, 1))
            xs = np.arange(len(us) + 1); w = 0.38
            a.bar(xs - w / 2, off_b, w, label="OFF (fixed)", color="tab:orange")
            a.bar(xs + w / 2, on_b, w, label="WRF (swap)", color="tab:green")
            for i, (bo, bn) in enumerate(zip(off_b, on_b)):
                a.text(i - w / 2, bo + 0.3, "%.1f" % bo, ha="center", fontsize=6)
                a.text(i + w / 2, bn + 0.3, "%.1f" % bn, ha="center", fontsize=6)
            a.set_xticks(xs); a.set_xticklabels([lab[u] for u in us] + ["all"])
            a.set_ylabel("first-tx DL BLER (%)")
            a.set_title("(3) OFF vs WRF per user  [lower WRF = swap lifts it]")
            a.legend(fontsize=7)
        else:
            # bottleneck weakest-RBG gain per period (fully-connected only)
            bott = db(wrbg[conn].min(axis=1)) if conn.any() else db(wrbg.min(axis=1))
            xs, yy = ccdf(bott)
            a.plot(xs, 100 * yy, "-", color="tab:blue", label="weakest-RBG gain")
            if thr:
                for tgt, g in thr:
                    if g is not None:
                        a.axvline(g, ls="--", color="tab:red",
                                  label="decode thr @%.0f%% BLER" % (100 * tgt))
                        break
            a.set_xlabel("weakest-RBG gain (dB)")
            a.set_ylabel("P(gain > x)  (%)")
            a.set_title("(3) Weakest-RBG-gain CCDF")
            a.legend(fontsize=7)

        title = "Measured first-tx DL BLER"
        if cf["label"]: title += "  —  %s" % cf["label"]
        fig.suptitle(title, fontsize=12, y=0.99)
        fig.text(0.5, 0.005, "   |   ".join(config_lines(cf)), ha="center",
                 va="bottom", fontsize=7.5, color="0.25")
        fig.tight_layout(rect=(0, 0.045, 1, 0.95))
        fig.savefig(out, dpi=300, bbox_inches="tight")
        fig.savefig(os.path.splitext(out)[0] + ".pdf", bbox_inches="tight")
        plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dl_harq")
    ap.add_argument("--swap", required=True, help="swap.jsonl (rnti->user + weakest-RBG + policy)")
    ap.add_argument("-o", "--out", default="swap_bler.png")
    ap.add_argument("--sessions", default=None)
    ap.add_argument("--mcs", default=None)
    ap.add_argument("--rbs-per-ru", type=int, default=None)
    ap.add_argument("--n-prb", type=int, default=104)
    ap.add_argument("--rus-per-user", type=int, default=None)
    ap.add_argument("--bler-targets", default="0.10,0.01")
    ap.add_argument("--mobile", action="store_true")
    ap.add_argument("--speed", default=None)
    ap.add_argument("--label", default=None)
    ap.add_argument("--note", default=None)
    add_filter_args(ap)               # ignore-policy flags (min-users,
    a = ap.parse_args()               # reconnect-guard, drop-stale, phase-trim, tmin/tmax)

    (T_sw, served, wrbg, pol_sw, swen, conn, phase_idx, rnti2u,
     per_r2u, fbw, fbmean, meta) = load_swap(
        a.swap, min_users=a.min_users, stale_n=a.drop_stale, guard_s=a.reconnect_guard,
        tmin=a.tmin, tmax=a.tmax, rpu_arg=a.rus_per_user)
    U = meta["U"]
    res = analyse(a.dl_harq, T_sw, served, wrbg, pol_sw, swen, per_r2u, U, CEN_GRID,
                  phase_idx, a.phase_trim)
    if (swen == 0).any() and (swen == 1).any():      # A/B run -> channel cross-check
        res["chan"] = channel_match(fbw, fbmean, wrbg, swen, conn, phase_idx, a.phase_trim, U)
    lab = user_labels(U, rnti2u, a.sessions)
    targets = [float(x) for x in a.bler_targets.split(",") if x.strip()]
    thr = [(t, gain_threshold(CEN_GRID, res["wtot"], res["wnk"], t)) for t in targets] \
        if len(res["ptot"]) <= 1 else None

    cf = build_config(meta, dict(
        label=a.label or os.path.basename(a.dl_harq), note=a.note, mcs=a.mcs,
        rbs_per_ru=a.rbs_per_ru, n_prb=a.n_prb, mobile=a.mobile, speed=a.speed))
    side = os.path.splitext(a.out)[0] + ".txt"
    txt = write_sidecar(side, cf, res, lab, U, thr, CEN_GRID)
    sys.stdout.write(txt)
    make_figure(a.out, cf, res, lab, U, thr, CEN_GRID, wrbg, conn, swen, pol_sw)
    print("wrote %s , %s and %s" % (a.out, os.path.splitext(a.out)[0] + ".pdf", side))


if __name__ == "__main__":
    main()