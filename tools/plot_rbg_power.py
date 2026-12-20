#!/usr/bin/env python3
"""
plot_rbg_power.py — RBG power distribution + cross-user correlation.

Produces two figures:
  <prefix>_power.png  one row per user, 2 panels:
      1. per-RBG power distribution (box plot, dB)
      2. best-RBG fraction (% of time each RBG is strongest)
  <prefix>_xcorr.png  cross-user correlation: user x user heatmap
      of mean Pearson corr of RBG power (dB)
and <prefix>_summary.txt.

STATIC / MOBILE tag (per user):
      ratio = (max - min of the per-RBG median dB) / (mean per-RBG IQR over time)
  ratio >  --static-ratio  -> STATIC-like  (stable frequency profile)
  ratio <= --static-ratio  -> MOBILE-like  (time fading dominates)

Usage:
  python3 plot_rbg_power.py CAP.rb.jsonl[.gz] --sessions ue_sessions.json \
      [-o rbg] [--K 12] [--bin-ms 100] [--trim-start 1] [--trim-end 1]
      [--reattach-guard 10] [--static-ratio 1.0] [--label NAME]
"""

import argparse, gzip, itertools, json, os, re, sys
import numpy as np
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt


def load_rnti_to_imsi(path):
    with open(path) as f:
        grouped = json.load(f)
    if isinstance(grouped, dict) and isinstance(grouped.get("users"), dict):
        grouped = grouped["users"]
    m = {}
    for imsi, sessions in grouped.items():
        if imsi == "UNKNOWN_IMSI":
            continue
        for s in (sessions if isinstance(sessions, list) else []):
            rh = s.get("rnti") if isinstance(s, dict) else None
            if rh is None or rh == "":
                continue
            try:
                r = (
                    int(rh, 16)
                    if isinstance(rh, str) and rh.lower().startswith("0x")
                    else int(rh)
                )
            except Exception:
                continue
            m[r] = imsi
    return m


def load(path, trim_start=0.0, trim_end=0.0):
    op = gzip.open if path.endswith(".gz") else open
    T, P, RN = [], [], []
    with op(path, "rt") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            T.append(d["t"])
            P.append(d["rb"])
            RN.append(d.get("rnti", -1))
    if not P:
        sys.exit("no samples in " + path)
    T = np.array(T, float)
    P = np.array(P, float)[:, 1:]  # drop first column (as in original)
    RN = np.array(RN)
    mins = (T - T[0]) / 60000.0
    k = (mins >= trim_start) & (mins <= mins[-1] - trim_end)
    if k.sum() < 100:  # trim too aggressive -> keep all
        k = np.ones(len(mins), bool)
    return T[k], P[k], RN[k]


def to_ru_lin(P, K):
    R = P.shape[1] // K
    return np.maximum(
        np.stack([P[:, r * K : (r + 1) * K].sum(1) for r in range(R)], 1), 1e-15
    )


def reattach_filter(T, RN, guard_s):
    """Drop +-guard_s around RNTI changes (reconnections). Returns keep mask."""
    keep = np.ones(len(RN), bool)
    if guard_s <= 0 or len(RN) < 2:
        return keep
    dt = np.median(np.diff(T)) if len(T) > 1 else 10.0
    g = int(round(guard_s * 1000.0 / max(dt, 1e-6)))
    for c in np.flatnonzero(RN[1:] != RN[:-1]) + 1:
        keep[max(0, c - g) : min(len(RN), c + g)] = False
    return keep if keep.sum() > 100 else np.ones(len(RN), bool)


def bin_db(T, M, T0, bin_ms):
    """Mean dB per time bin. Returns (bin_ids, array[nbins_present, R])."""
    b = np.floor((T - T0) / bin_ms).astype(int)
    b -= b.min() if len(b) else 0
    n = b.max() + 1
    cnt = np.bincount(b, minlength=n)
    out = np.full((n, M.shape[1]), np.nan)
    ok = cnt > 0
    for r in range(M.shape[1]):
        out[ok, r] = np.bincount(b, weights=M[:, r], minlength=n)[ok] / cnt[ok]
    return out, ok, b


def pearson(a, b):
    if len(a) < 3 or a.std() == 0 or b.std() == 0:
        return np.nan
    return float(np.corrcoef(a, b)[0, 1])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cap")
    ap.add_argument(
        "-o", "--out", default=None, help="output file prefix (default: capture name)"
    )
    ap.add_argument(
        "--outdir", default=None, help="output folder (default: <capture folder>/plots)"
    )
    ap.add_argument("--K", type=int, default=12)
    ap.add_argument("--bin-ms", type=float, default=100.0)
    ap.add_argument("--trim-start", type=float, default=1.0)
    ap.add_argument("--trim-end", type=float, default=1.0)
    ap.add_argument("--reattach-guard", type=float, default=10.0)
    ap.add_argument(
        "--static-ratio",
        type=float,
        default=1.0,
        help="STATIC if (spread of RBG medians)/(mean IQR over time) > this",
    )
    ap.add_argument("--label", default=None)
    ap.add_argument(
        "--sessions",
        default=None,
        help="ue_sessions.json: split per user (IMSI). Required for cross-user plot.",
    )
    a = ap.parse_args()

    outdir = a.outdir or os.path.join(os.path.dirname(os.path.abspath(a.cap)), "plots")
    os.makedirs(outdir, exist_ok=True)
    stem = a.out or re.sub(
        r"\.rb\.jsonl(\.gz)?$|\.jsonl(\.gz)?$", "", os.path.basename(a.cap)
    )
    prefix = os.path.join(outdir, stem)
    T, P_all, RN = load(a.cap, a.trim_start, a.trim_end)
    if a.sessions:
        r2i = load_rnti_to_imsi(a.sessions)
        ukeys = np.array([r2i.get(int(r)) for r in RN], dtype=object)
        users = sorted({u for u in ukeys if u is not None}, key=str)
        if not users:
            sys.exit("no records resolved to a user via --sessions")
    else:
        ukeys = np.array(["all"] * len(RN), dtype=object)
        users = ["all"]
    label = a.label or a.cap.split("/")[-1]
    T0 = T[0]

    # ---- per-user data ----
    U = {}
    for u in users:
        m = ukeys == u
        Tu, Pu, RNu = T[m], P_all[m], RN[m]
        k = reattach_filter(Tu, RNu, a.reattach_guard)
        Tu, Pu = Tu[k], Pu[k]
        if len(Tu) < 10:
            continue
        Plin = to_ru_lin(Pu, a.K)
        U[u] = dict(T=Tu, M=10 * np.log10(Plin))
    if not U:
        sys.exit("no user has enough samples")
    users = list(U)
    summary = []

    # ================= Figure 1: power distribution =================
    nU = len(users)
    fig, axes = plt.subplots(nU, 2, figsize=(12, 4.4 * nU), squeeze=False)
    for row, u in enumerate(users):
        M = U[u]["M"]
        R = M.shape[1]
        best = M.argmax(1)
        frac = np.array([100 * (best == r).mean() for r in range(R)])
        ax = axes[row]
        bp = ax[0].boxplot(
            [M[:, r] for r in range(R)],
            showfliers=False,
            patch_artist=True,
            medianprops=dict(color="k"),
        )
        for box in bp["boxes"]:
            box.set_facecolor("#8fb3e0")
        ax[0].set_xticks(range(1, R + 1))
        ax[0].set_xticklabels([f"RBG{r}" for r in range(R)])
        ax[0].set_ylabel("RBG power (dB)")
        ax[0].set_title(f"user {u} — per-RBG power (K={a.K})")
        ax[0].grid(alpha=0.3, axis="y")

        bars = ax[1].bar(
            [f"RBG{r}" for r in range(R)], frac, color="#d62728", alpha=0.8
        )
        for b, fr in zip(bars, frac):
            ax[1].text(
                b.get_x() + b.get_width() / 2,
                fr + 0.5,
                f"{fr:.0f}%",
                ha="center",
                fontsize=9,
            )
        ax[1].axhline(100 / R, ls="--", c="k", lw=1, label=f"uniform ({100/R:.0f}%)")

        # static: stable frequency profile (RBG medians differ by more than the
        # time fluctuation inside an RBG); mobile: time fading dominates
        med = np.median(M, axis=0)
        iqr = np.percentile(M, 75, axis=0) - np.percentile(M, 25, axis=0)
        ratio = (med.max() - med.min()) / max(float(iqr.mean()), 1e-9)
        tag = (
            f"STATIC-like "
            if ratio > a.static_ratio
            else f"MOBILE-like"
        )
        ax[1].set_ylabel("% of time best")
        ax[1].set_title(f"best-RBG fraction — {tag}")
        ax[1].set_ylim(0, max(frac.max() * 1.2, 100 / R * 1.5))
        ax[1].grid(alpha=0.3, axis="y")
        ax[1].legend(fontsize=8)

        summary.append(
            f"user {u}: n={len(M)} best-frac "
            + ", ".join(f"RBG{r}={frac[r]:.0f}%" for r in range(R))
            + f" ({tag})"
        )
    fig.suptitle(f"RBG power distribution — {label}", fontsize=13)
    fig.tight_layout(rect=[0, 0, 1, 0.97])
    p1 = f"{prefix}_power.png"
    fig.savefig(p1, dpi=120)
    plt.close(fig)

    # ================= Figure 2: cross-user correlation =================
    p2 = None
    if len(users) < 2:
        print(
            "only one user: skipping cross-user correlation (need --sessions with >=2 users)"
        )
    else:
        binned = {}
        nb = int(np.ceil((max(U[u]["T"].max() for u in users) - T0) / a.bin_ms)) + 2
        for u in users:
            M = U[u]["M"]
            b = np.floor((U[u]["T"] - T0) / a.bin_ms).astype(int)
            cnt = np.bincount(b, minlength=nb)
            arr = np.full((nb, M.shape[1]), np.nan)
            ok = cnt > 0
            for r in range(M.shape[1]):
                arr[ok, r] = np.bincount(b, weights=M[:, r], minlength=nb)[ok] / cnt[ok]
            binned[u] = arr
        R = binned[users[0]].shape[1]
        pairs = list(itertools.combinations(range(len(users)), 2))
        C = np.eye(len(users))
        per_rbg, nbins = {}, {}
        for i, j in pairs:
            A, B = binned[users[i]], binned[users[j]]
            common = ~np.isnan(A[:, 0]) & ~np.isnan(B[:, 0])
            nbins[(i, j)] = int(common.sum())
            per_rbg[(i, j)] = np.array(
                [pearson(A[common, r], B[common, r]) for r in range(R)]
            )
            C[i, j] = C[j, i] = (
                np.nanmean(per_rbg[(i, j)]) if nbins[(i, j)] >= 3 else np.nan
            )

        short = [str(u)[-6:] for u in users]  # e.g. ...020049 -> 020049
        n = len(users)
        side = max(5.5, 1.5 * n + 2.5)
        fig, axh = plt.subplots(figsize=(side, side * 0.9))
        im = axh.imshow(C, vmin=-1, vmax=1, cmap="coolwarm")
        axh.set_xticks(range(n))
        axh.set_yticks(range(n))
        axh.set_xticklabels(short, rotation=45, ha="right", fontsize=11)
        axh.set_yticklabels(short, fontsize=11)
        for i in range(n):
            for j in range(n):
                v = C[i, j]
                axh.text(
                    j,
                    i,
                    "n/a" if np.isnan(v) else f"{v:.2f}",
                    ha="center",
                    va="center",
                    fontsize=13,
                    fontweight="bold" if i == j else "normal",
                    color="w" if abs(np.nan_to_num(v)) > 0.6 else "k",
                )
        axh.set_title("Cross-user mean RBG correlation\n", fontsize=11)
        fig.colorbar(im, ax=axh, fraction=0.046, pad=0.04, label="Pearson (dB)")
        for i, j in pairs:
            summary.append(
                f"xcorr {users[i]} vs {users[j]}: mean={C[i, j]:.2f} "
                f"per-RBG={np.round(per_rbg[(i, j)], 2).tolist()} bins={nbins[(i, j)]}"
            )
        fig.tight_layout()
        p2 = f"{prefix}_xcorr.png"
        fig.savefig(p2, dpi=120)
        plt.close(fig)

    txt = f"{prefix}_summary.txt"
    with open(txt, "w") as f:
        f.write("\n".join(summary) + "\n")
    print("\n".join(summary))
    print("wrote", p1, p2 or "(no xcorr)", txt)


if __name__ == "__main__":
    main()