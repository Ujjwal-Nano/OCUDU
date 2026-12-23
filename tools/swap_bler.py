#!/usr/bin/env python3
"""swap_bler.py — measured DL BLER analysis for a swap run.

Reads the per-TB DL HARQ-ACK log (dl_harq.jsonl: {slot, rnti, ack, tbs}) and,
when given the per-RU scheduler log (swap.jsonl), joins them BY SLOT (shared gNB
SFN clock, wraps at 20480; both logs are chronological so each is unwrapped in
record order) to label every TB with its user and that period's served power and
policy. Produces three panels + a .txt sidecar carrying the full run config
(MCS, occupancy, swap period, policy, epsilon) so runs compare later.

  Panel 1  Per-user measured DL BLER = count(ack==0)/count(all), per user + overall.
  Panel 2  BLER vs served-power waterfall: every TB binned by its user's served
           power that period; BLER per bin. Shows the operating point of the MCS
           (if it bottoms out well above 0, the MCS is too aggressive).
  Panel 3  - If the log holds MORE THAN ONE policy (rotation / A-B run):
             measured weakest-user BLER per policy (incl. no-swap) -> the
             swap-vs-no-swap reliability result, MEASURED on the air.
           - Else (single policy): outage at fixed BLER target(s) -> for each
             target, the served power it needs (from the waterfall) and the
             fraction of periods the weakest user falls below it. Informational.

BLER target(s) with --bler-targets. Reconnection periods (any user with no CSI)
are excluded from the weakest-user distribution. Mirrors the other tools'
conventions: writes a .txt sidecar + a vector PDF.

Usage:
  swap_bler.py <dl_harq.jsonl> --swap <swap.jsonl> -o out.png
               [--sessions ue_sessions.json] [--mcs 10] [--rbs-per-ru 8]
               [--n-prb 104] [--min-users 4] [--rus-per-user R]
               [--bler-targets 0.35,0.30,0.25,0.10] [--mobile] [--speed V]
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


def unwrap_stream(prev_uw, prev_slot, slot):
    """Chronological SFN unwrap: add WRAP each time the slot counter drops."""
    if prev_slot is None:
        return slot
    d = slot - prev_slot
    if d < -WRAP // 2:
        prev_uw += WRAP
    return prev_uw + (slot - prev_slot) if prev_slot is not None else slot


def load_swap(path, min_users, rpu_arg):
    """Return per-period unwrapped slot, served matrix, weakest flags, policy,
    plus rnti->u map and meta."""
    uw = []; served = []; pol = []; conn = []; T = []; swen = []
    rnti2u = {}; U0 = None; R0 = None; rpu = rpu_arg; eps = None; pols = {}
    prev_uw = 0; prev_slot = None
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
        us = [e for e in d.get("users", []) if e.get("rnti", 0) and e.get("csi")]
        if len(us) < min_users:
            continue
        if R0 is None: R0 = len(us[0]["csi"])
        U = len(us)
        if U0 is None: U0 = U
        if U < U0: continue
        sv = np.zeros(U0); ok = True
        for e in us:
            u = e.get("u")
            if u is None or u >= U0:
                continue
            rnti2u[int(e["rnti"])] = u
            sv[u] = e.get("served", 0.0)
        slot = int(d.get("slot", 0))
        if prev_slot is not None and slot - prev_slot < -WRAP // 2:
            prev_uw += WRAP
        cur = prev_uw + slot
        prev_slot = slot
        uw.append(cur); served.append(sv); pol.append(p)
        swen.append(int(d.get("swap_enabled", 1)))
        conn.append(bool((sv > 1e-6).all()))
        T.append(float(d.get("t", len(T))))
    if not served:
        sys.exit("swap_bler: no usable swap periods")
    if rpu in (None, 0): rpu = max(1, R0 // U0)
    T = np.array(T); dt = np.diff(T); good = dt[dt > 0]
    per = float(np.median(good)) if len(good) else 20.0
    meta = dict(U=U0, R=R0, rpu=int(rpu), epsilon=eps, policies=pols, per=per)
    return (np.array(uw), np.array(served), np.array(pol, object),
            np.array(swen), np.array(conn), rnti2u, meta)


def analyse(dl_path, uw_sw, served, pol_sw, swen, rnti2u, U, grid):
    """Stream dl_harq, join to swap period by slot, accumulate BLER stats."""
    tot = np.zeros(U); nk = np.zeros(U)                 # per user
    wtot = np.zeros(len(grid) - 1); wnk = np.zeros(len(grid) - 1)  # waterfall
    ptot = {}; pnk = {}                                 # per policy (weakest user)
    overall_tot = overall_nk = 0
    weak_of = served.argmin(axis=1)                     # weakest user per period
    j = 0; P = len(uw_sw)
    prev_uw = 0; prev_slot = None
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
        cur = prev_uw + slot
        prev_slot = slot
        # advance swap pointer to the period active at/just before this TB
        while j + 1 < P and uw_sw[j + 1] <= cur:
            j += 1
        nack = (ack == 0)
        overall_tot += 1; overall_nk += nack
        tot[u] += 1; nk[u] += nack
        sv = served[j, u]
        if sv > 1e-6:
            b = np.digitize(10 * np.log10(sv), grid) - 1
            if 0 <= b < len(wtot):
                wtot[b] += 1; wnk[b] += nack
        if u == weak_of[j]:
            ph = (pol_sw[j] or "?") if swen[j] else "off"
            ptot[ph] = ptot.get(ph, 0) + 1
            pnk[ph] = pnk.get(ph, 0) + nack
    return dict(tot=tot, nk=nk, wtot=wtot, wnk=wnk, ptot=ptot, pnk=pnk,
               overall=(overall_nk / max(overall_tot, 1), overall_tot))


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
                speed=cfg.get("speed"))


def config_lines(cf):
    v = lambda x, f="%s": ("n/a" if x is None else (f % x))
    return [
        "MCS=%s  users=%d  RBGs=%d  rus_per_user=%d  rbs_per_ru=%s  N_PRB=%s  occupancy=%s"
        % (v(cf["mcs"]), cf["users"], cf["rbgs"], cf["rus_per_user"],
           v(cf["rbs_per_ru"]), v(cf["n_prb"]), v(cf["occupancy_pct"], "%.0f%%")),
        "swap_period=%.0f ms  policy(count)=%s  epsilon=%s  mobility=%s  speed=%s"
        % (cf["swap_period_ms"], cf["policy"], v(cf["epsilon"]), cf["mobility"], v(cf["speed"])),
    ]


def outage_at_bler(grid, wtot, wnk, weak_served_db, targets):
    """Invert the waterfall (monotone) -> required power per target; outage =
    P(weakest served < required)."""
    cen = 0.5 * (grid[:-1] + grid[1:])
    m = wtot >= 30
    if m.sum() < 3:
        return []
    x = cen[m]; y = wnk[m] / wtot[m]
    # isotonic-decreasing (PAVA) so the inversion is clean
    yy = y[::-1].copy(); w = np.ones_like(yy); i = 0
    while i < len(yy) - 1:
        if yy[i] > yy[i + 1]:
            nv = (yy[i] * w[i] + yy[i + 1] * w[i + 1]) / (w[i] + w[i + 1])
            yy[i] = yy[i + 1] = nv; w[i] = w[i + 1] = w[i] + w[i + 1]; i = max(i - 1, 0)
        else:
            i += 1
    ym = yy[::-1]
    order = np.argsort(ym)
    out = []
    lo = ym.min()
    for T in targets:
        if T < lo:
            out.append((T, None, None)); continue
        gth = float(np.interp(T, ym[order], x[order]))
        oo = float((weak_served_db < gth).mean())
        out.append((T, gth, oo))
    return out, float(lo)


def write_sidecar(path, cf, res, lab, U, oab):
    L = ["swap_bler — %s" % (cf["label"] or os.path.basename(path))]
    if cf["note"]: L.append("note: %s" % cf["note"])
    L.append("")
    L.append("## config (for cross-run comparison)")
    L += ["  " + s for s in config_lines(cf)]
    L.append("")
    L.append("## [1] per-user measured DL BLER")
    ov, ovn = res["overall"]
    L.append("  overall BLER = %.1f%%  (%d TBs)" % (100 * ov, ovn))
    for u in range(U):
        t = res["tot"][u]
        if t:
            L.append("  %-8s BLER = %5.1f%%  (%d TBs)" % (lab[u], 100 * res["nk"][u] / t, int(t)))
    L.append("")
    L.append("## [2] BLER vs served power (waterfall, bins with >=30 TBs)")
    cen = 0.5 * (CEN_GRID[:-1] + CEN_GRID[1:])
    for b in range(len(res["wtot"])):
        if res["wtot"][b] >= 30:
            L.append("  %6.1f dB : BLER %5.1f%%  (%d TBs)"
                     % (cen[b], 100 * res["wnk"][b] / res["wtot"][b], int(res["wtot"][b])))
    L.append("")
    if len(res["ptot"]) > 1:
        L.append("## [3] measured WEAKEST-USER BLER per phase (off vs swap / rotation)")
        for pl in sorted(res["ptot"]):
            t = res["ptot"][pl]
            L.append("  %-8s weakest-user BLER = %5.1f%%  (%d TBs)"
                     % (pl, 100 * res["pnk"][pl] / max(t, 1), t))
    elif oab:
        rows, lo = oab
        L.append("## [3] outage at fixed BLER target (single-policy; informational)")
        L.append("  (MCS waterfall bottoms at ~%.0f%% BLER — targets below that unreachable)" % (100 * lo))
        L.append("  %-10s %-16s %-s" % ("BLER tgt", "req power (dB)", "weakest-user outage"))
        for T, gth, oo in rows:
            if gth is None:
                L.append("  %-10s %-16s %s" % ("%.0f%%" % (100 * T), "unreachable", "-"))
            else:
                L.append("  %-10s %-16.2f %.1f%%" % ("%.0f%%" % (100 * T), gth, 100 * oo))
    txt = "\n".join(L) + "\n"
    open(path, "w").write(txt)
    return txt


CEN_GRID = np.arange(-40, 2.0001, 1.0)


def make_figure(out, cf, res, lab, U, oab):
    with plt.rc_context(RC):
        fig, ax = plt.subplots(1, 3, figsize=(13.5, 4.6))
        a = ax[0]
        us = [u for u in range(U) if res["tot"][u] > 0]
        bl = [100 * res["nk"][u] / res["tot"][u] for u in us]
        a.bar(range(len(us)), bl, color="tab:blue")
        for i, b in enumerate(bl):
            a.text(i, b + 0.5, "%.1f" % b, ha="center", fontsize=8)
        a.axhline(100 * res["overall"][0], ls="--", color="0.3",
                  label="overall %.1f%%" % (100 * res["overall"][0]))
        a.set_xticks(range(len(us))); a.set_xticklabels([lab[u] for u in us])
        a.set_ylabel("DL BLER (%)"); a.set_title("(1) Per-user measured BLER"); a.legend()

        a = ax[1]
        cen = 0.5 * (CEN_GRID[:-1] + CEN_GRID[1:])
        m = res["wtot"] >= 30
        a.plot(cen[m], 100 * res["wnk"][m] / res["wtot"][m], "o-")
        a.set_xlabel(r"served power $\Gamma$ (dB)")
        a.set_ylabel("DL BLER (%)"); a.set_title("(2) BLER vs served power")

        a = ax[2]
        if len(res["ptot"]) > 1:
            pls = sorted(res["ptot"])
            bl = [100 * res["pnk"][p] / max(res["ptot"][p], 1) for p in pls]
            a.bar(range(len(pls)), bl, color="tab:green")
            for i, b in enumerate(bl):
                a.text(i, b + 0.5, "%.1f" % b, ha="center", fontsize=8)
            a.set_xticks(range(len(pls))); a.set_xticklabels(pls, rotation=20)
            a.set_ylabel("weakest-user BLER (%)")
            a.set_title("(3) Weakest-user BLER per phase")
        elif oab:
            rows, lo = oab
            xs = [100 * T for T, g, o in rows if g is not None]
            ys = [100 * o for T, g, o in rows if g is not None]
            a.plot(xs, ys, "s-")
            a.set_xlabel("BLER target (%)"); a.set_ylabel("weakest-user outage (%)")
            a.set_title("(3) Outage at fixed BLER")
        else:
            a.text(0.5, 0.5, "no swap log\n(join unavailable)", ha="center", va="center")

        title = "Measured DL BLER"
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
    ap.add_argument("--swap", required=True, help="swap.jsonl (for rnti->user + served + policy join)")
    ap.add_argument("-o", "--out", default="swap_bler.png")
    ap.add_argument("--sessions", default=None)
    ap.add_argument("--mcs", default=None)
    ap.add_argument("--rbs-per-ru", type=int, default=None)
    ap.add_argument("--n-prb", type=int, default=104)
    ap.add_argument("--min-users", type=int, default=4)
    ap.add_argument("--rus-per-user", type=int, default=None)
    ap.add_argument("--bler-targets", default="0.35,0.30,0.25,0.10")
    ap.add_argument("--mobile", action="store_true")
    ap.add_argument("--speed", default=None)
    ap.add_argument("--label", default=None)
    ap.add_argument("--note", default=None)
    a = ap.parse_args()

    uw_sw, served, pol_sw, swen, conn, rnti2u, meta = load_swap(a.swap, a.min_users, a.rus_per_user)
    U = meta["U"]
    res = analyse(a.dl_harq, uw_sw, served, pol_sw, swen, rnti2u, U, CEN_GRID)
    lab = user_labels(U, rnti2u, a.sessions)
    weak_db = db(served[conn].min(axis=1)) if conn.any() else db(served.min(axis=1))
    targets = [float(x) for x in a.bler_targets.split(",") if x.strip()]
    oab = outage_at_bler(CEN_GRID, res["wtot"], res["wnk"], weak_db, targets) \
        if len(res["ptot"]) <= 1 else None

    cf = build_config(meta, dict(
        label=a.label or os.path.basename(a.dl_harq), note=a.note, mcs=a.mcs,
        rbs_per_ru=a.rbs_per_ru, n_prb=a.n_prb, mobile=a.mobile, speed=a.speed))
    side = os.path.splitext(a.out)[0] + ".txt"
    txt = write_sidecar(side, cf, res, lab, U, oab)
    sys.stdout.write(txt)
    make_figure(a.out, cf, res, lab, U, oab)
    print("wrote %s , %s and %s" % (a.out, os.path.splitext(a.out)[0] + ".pdf", side))


if __name__ == "__main__":
    main()