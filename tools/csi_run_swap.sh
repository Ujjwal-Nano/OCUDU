#!/bin/bash
# csi_run_swap.sh — SWAP-TEST pipeline: capture -> correlate -> convert ->
#                   per-user CSI + swapping analyses -> git.
#   csi_run_swap.sh start                 # clear logs BEFORE launching the gNB
#   csi_run_swap.sh mark                  # after gNB up + all phones attached: reset data logs
#   csi_run_swap.sh save <name> [--amf-host user@host] ["note"]
#
# gNB METRICS TABLE (Fix A): launch the gNB wrapped so the table is timestamped +
# tee'd to $GNB_TABLE (default ~/gnb_ab.log), with du_report_period:20 in the yaml:
#   sudo script -q -c "./build/apps/gnb/gnb -c configs/gnb_srs_test.yaml" /dev/null \
#        | ts '%.s' | tee ~/gnb_ab.log      # press 't' if autostart_stdout_metrics is off
# 'mark' remembers the table position; 'save' slices mark->save into $BASE.gnb_table.log.
#
# per-TB UL CRC (Fix B): the gNB writes $CRC (/tmp/pusch_crc.jsonl) itself.
# per-TB DL HARQ-ACK (Fix B twin): the gNB writes $DL (/tmp/dl_harq.jsonl) itself.
# per-subcarrier complex CFR: the gNB writes $CFR (/tmp/srs_cfr.jsonl) itself.
# 'mark' truncates them; 'save' copies them next to $BASE.swap.jsonl (join by slot/t).
set -e
RB=/tmp/srs_rb.jsonl            # per-RB producer log (~50/s)
SW=/tmp/swap_metrics.jsonl      # per-RU scheduler log (traffic-gated)
GL=/tmp/gnb_srs_test.log        # gNB detail log (SRS/PHY/events, from yaml log sink)
RM=/tmp/rnti_map.jsonl          # gNB rnti->5G-S-TMSI map (Option B: RRC-setup tap)
GNB_TABLE=${GNB_TABLE:-/home/tud/gnb_ab.log}   # gNB metrics TABLE, tee'd via script|ts|tee (Fix A)
CRC=/tmp/pusch_crc.jsonl        # per-TB UL PUSCH CRC log (Fix B, written by the gNB)
DL=/tmp/dl_harq.jsonl           # per-TB DL HARQ-ACK log (Fix B twin, written by the gNB)
CFR=/tmp/srs_cfr.jsonl          # per-subcarrier complex CFR (interference analysis; large, written by the gNB)
TBLPOS=/tmp/csi_table_start.txt                # table line-count remembered at 'mark'
STARTFILE=/tmp/csi_capture_start.txt
REPO=/home/tud/OCUDU
GNB_YAML="$REPO/configs/gnb_srs_test.yaml"
# Single source of truth: the gNB yaml decides the RU layout. Everything
# downstream (rb_to_ru, plots) inherits it, so you set it in ONE place.
RBS_PER_RU=${RBS_PER_RU:-$(grep -oP 'rbs_per_ru:\s*\K[0-9]+' "$GNB_YAML" 2>/dev/null | head -1)}
RBS_PER_RU=${RBS_PER_RU:-16}       # fallback if the yaml read fails
NUM_USERS=${NUM_USERS:-$(grep -oP 'num_users:\s*\K[0-9]+' "$GNB_YAML" 2>/dev/null | head -1)}
NUM_USERS=${NUM_USERS:-3}          # expected user count (for weakest-user min-users)
RUS_PER_USER=${RUS_PER_USER:-$(grep -oP 'rus_per_user:\s*\K[0-9]+' "$GNB_YAML" 2>/dev/null | head -1)}
RUS_PER_USER=${RUS_PER_USER:-1}    # RUs per user (R). Tools handle R>=1.
# MCS + PRB count for the NEW currency / BLER tools. MCS isn't in the swap log, so
# read it from the yaml (override with MCS=.. ./csi_run_swap.sh save ...).
# If the saved footer later prints MCS=n/a, fix this grep pattern to your yaml.
MCS=${MCS:-$(grep -oP '(fixed_dl_mcs|dl_mcs|mcs)\s*:\s*\K[0-9]+' "$GNB_YAML" 2>/dev/null | head -1)}
N_PRB=${N_PRB:-104}                # sounded PRBs, for occupancy % in the new tools
AMF_HOST=${AMF_HOST:-user@192.168.200.207}   # override per-call with --amf-host, or export AMF_HOST=

# Ignore-policy filters for swap_bler.py (reconnection / stale / phase-trim guards).
# Set once here; override per-call, e.g.  RECONNECT_GUARD=2 DROP_STALE=50 PHASE_TRIM=3 ./csi_run_swap.sh save ...
RECONNECT_GUARD=${RECONNECT_GUARD:-2.0}   # drop N s after the connected-RNTI set changes (reconnect transient)
DROP_STALE=${DROP_STALE:-50}              # drop periods where a user's CSI is frozen > N consecutive records
PHASE_TRIM=${PHASE_TRIM:-3}               # drop the first N periods after each A/B (swap_enabled) toggle
SWAP_FILTERS="--reconnect-guard $RECONNECT_GUARD --drop-stale $DROP_STALE --phase-trim $PHASE_TRIM"

case "$1" in
  start)
    sudo rm -f "$RB" "$SW" "$GL" "$RM" "$CFR" 2>/dev/null || true
    date +"%Y-%m-%d %H:%M:%S" > "$STARTFILE"
    echo "cleared logs — now start the gNB and run the swap experiment"
    ;;

  mark)
    # Run AFTER the gNB is up and ALL phones have attached. Truncate in place
    # (the gNB holds the fds). Only the DATA logs are reset; rnti_map + gNB log kept.
    for f in "$RB" "$SW" "$CRC" "$DL" "$CFR"; do
      [ -e "$f" ] && sudo truncate -s 0 "$f"
    done
    date +"%Y-%m-%d %H:%M:%S" > "$STARTFILE"
    # gNB metrics TABLE is append-only (gNB holds the tee fd) — remember its length, slice at 'save'.
    [ -s "$GNB_TABLE" ] && wc -l < "$GNB_TABLE" > "$TBLPOS" || echo 0 > "$TBLPOS"
    echo "marked: data logs (per-RB + swap + ul-crc + dl-harq + cfr) reset at all-attached point."
    echo "        rnti_map + gnb log kept for correlation. record the experiment now."
    ;;

  save)
    [ -z "$2" ] && { echo "usage: csi_run_swap.sh save <name> [--amf-host user@host] [note]"; exit 1; }
    [ -s "$RB" ] || { echo "ERROR: $RB empty — did the gNB run with SRS enabled?"; exit 1; }
    [ -s "$SW" ] || echo "WARNING: $SW empty — swap log not produced (did the swap run WITH traffic?)." >&2
    NAME="$2"; shift 2
    while [ $# -gt 0 ]; do
      case "$1" in
        --amf-host) AMF_HOST="$2"; shift 2 ;;
        *) break ;;
      esac
    done
    NOTE="${1:-no note}"
    EXPECT_RUS=$(( NUM_USERS * RUS_PER_USER ))
    echo "RU layout (from $GNB_YAML): rbs_per_ru=$RBS_PER_RU  num_users=$NUM_USERS  rus_per_user=$RUS_PER_USER  -> expect $EXPECT_RUS RU(s)"
    echo "BLER/currency config: MCS=${MCS:-n/a}  N_PRB=$N_PRB"
    STAMP=$(date +%Y%m%d_%H%M); BASE="${STAMP}_$NAME"
    SUB="Swap_test"
    D="$REPO/datasets/$SUB/$NAME"; P="$D/plots"; mkdir -p "$P"
    echo "$NOTE" > "$D/$BASE.txt"

    # raw per-RB (archival, local-only)
    sudo cp "$RB" "$D/$BASE.rb.jsonl"; sudo chown "$USER" "$D/$BASE.rb.jsonl"; gzip -9f "$D/$BASE.rb.jsonl"

    # raw per-subcarrier CFR (archival, local-only; large -> gzipped). Only if non-empty:
    # produced only when the gNB was built/run with the CFR dump enabled. Joins to swap/dl_harq by t.
    if [ -s "$CFR" ]; then
      sudo cp "$CFR" "$D/$BASE.cfr.jsonl"; sudo chown "$USER" "$D/$BASE.cfr.jsonl"; gzip -9f "$D/$BASE.cfr.jsonl"
      echo ">> saved CFR: $D/$BASE.cfr.jsonl.gz"
    fi

    # gNB detail log (SRS/PHY events), if captured — archived + used for AMF fallback
    if [ -s "$GL" ]; then
      n="$D/$BASE.$(basename "$GL")"
      sudo cp "$GL" "$n"; sudo chown "$USER" "$n"; gzip -9f "$n"
    fi

    # ---- rnti -> user correlation (for per-user CSI labels) ----
    SESSIONS=""
    LABELMAP="$REPO/tools/tmsi_labels.json"
    LABELARG=""
    [ -s "$LABELMAP" ] && LABELARG="--label-map $LABELMAP"
    GLGZ="$D/$BASE.gnb_srs_test.log.gz"
    if [ -s "$GLGZ" ]; then
      python3 "$REPO/tools/rnti_map_from_gnblog.py" "$GLGZ" \
              -o "$D/$BASE.rnti_map.jsonl" 2>&1 | sed 's/^/  [rnti-map] /' || true
    fi
    if [ ! -s "$D/$BASE.rnti_map.jsonl" ] && [ -s "$RM" ]; then
      echo "  [rnti-map] log rebuild empty — falling back to RRC-setup tap" >&2
      sudo cp "$RM" "$D/$BASE.rnti_map.jsonl"; sudo chown "$USER" "$D/$BASE.rnti_map.jsonl"
    fi
    if [ -s "$D/$BASE.rnti_map.jsonl" ]; then
      AMF_SINCE=$(cat "$STARTFILE" 2>/dev/null || echo "")
      if [ -n "$AMF_SINCE" ]; then
        _st_epoch=$(date -d "$AMF_SINCE" +%s 2>/dev/null || echo "")
        if [ -n "$_st_epoch" ]; then
          AMF_LOOKBACK=$(date -d "@$((_st_epoch - 900))" +"%Y-%m-%d %H:%M:%S")
        else
          AMF_LOOKBACK=$(date -d "30 minutes ago" +"%Y-%m-%d %H:%M:%S")
        fi
      else
        AMF_LOOKBACK=$(date -d "30 minutes ago" +"%Y-%m-%d %H:%M:%S")
      fi
      AMF_UNTIL=$(date +"%Y-%m-%d %H:%M:%S")
      if python3 "$REPO/tools/correlate_rnti_imsi.py" \
            --rnti-map "$D/$BASE.rnti_map.jsonl" \
            --amf-since "$AMF_LOOKBACK" --amf-until "$AMF_UNTIL" \
            --amf-host "$AMF_HOST" \
            $LABELARG \
            --group-out "$D/$BASE.ue_sessions.json"; then
        SESSIONS="$D/$BASE.ue_sessions.json"
        echo "correlation: Option B (rnti->TMSI gNB, TMSI->IMSI via AMF, grouped by IMSI)"
      else
        echo "WARNING: rnti-map+AMF correlation failed — retrying rnti-map alone (TMSI keys)" >&2
        if python3 "$REPO/tools/correlate_rnti_imsi.py" \
              --rnti-map "$D/$BASE.rnti_map.jsonl" \
              $LABELARG \
              --group-out "$D/$BASE.ue_sessions.json"; then
          SESSIONS="$D/$BASE.ue_sessions.json"
          echo "correlation: Option B (rnti->TMSI only, AMF unreachable — TMSI keys)"
        fi
      fi
    fi
    if [ -z "$SESSIONS" ]; then
      echo "WARNING: no correlation — per-user CSI will fall back to single-user (u=0) labels." >&2
    fi

    # Drop unresolved (non-IMSI) user keys so only real 15-digit IMSI users remain.
    if [ -n "$SESSIONS" ]; then
      python3 -c "
import json,sys
d=json.load(open('$SESSIONS'))
users=d['users'] if isinstance(d,dict) and isinstance(d.get('users'),dict) else d
clean={k:v for k,v in users.items() if str(k).isdigit() and len(str(k))==15}
dropped=set(users)-set(clean)
if dropped: print('dropped unresolved (non-IMSI) user key(s):', ', '.join(sorted(dropped)), file=sys.stderr)
if clean: json.dump(clean, open('$SESSIONS','w'), indent=2)
else: print('WARNING: no IMSI users after filter; keeping original sessions', file=sys.stderr)
" || true
    fi

    # per-RU view (for the CSI plot), split by real user when correlation succeeded
    zcat "$D/$BASE.rb.jsonl.gz" > /tmp/_rb.jsonl
    python3 "$REPO/tools/rb_to_ru.py" /tmp/_rb.jsonl -o "$D/$BASE.jsonl" \
            --rbs-per-ru "$RBS_PER_RU" --skip-rb0 \
            ${SESSIONS:+--sessions "$SESSIONS"}
    rm -f /tmp/_rb.jsonl

    # ---- (1) CSI power per user ----
    python3 "$REPO/tools/plot_csi.py" "$D/$BASE.jsonl" -o "$P/$BASE.png" --rbs-per-ru "$RBS_PER_RU"

    # ---- (1b) coherence time + coherence bandwidth per user ----
    python3 "$REPO/tools/coherence_metrics.py" "$D/$BASE.rb.jsonl.gz" \
            -o "$P/${BASE}_coh.png" --K "$RBS_PER_RU" --label "$BASE" \
            --csv "$D/$BASE.coherence.csv" \
            ${SPEED:+--speed "$SPEED"} \
            ${SESSIONS:+--sessions "$SESSIONS"} || true

    # ---- (1c) RBG power distribution + cross-user correlation matrix ----
    python3 "$REPO/tools/plot_rbg_power.py" "$D/$BASE.rb.jsonl.gz" \
            --K "$RBS_PER_RU" --label "$BASE" \
            --outdir "$P" -o "$BASE" \
            ${SESSIONS:+--sessions "$SESSIONS"} || true

    # copy the swap log — input to every swapping analysis below
    if [ -s "$SW" ]; then
      sudo cp "$SW" "$D/$BASE.swap.jsonl"; sudo chown "$USER" "$D/$BASE.swap.jsonl"
    fi

    # per-TB UL PUSCH CRC log (Fix B) — joins to swap by slot
    if [ -s "$CRC" ]; then
      sudo cp "$CRC" "$D/$BASE.pusch_crc.jsonl"; sudo chown "$USER" "$D/$BASE.pusch_crc.jsonl"
      echo ">> saved pusch CRC: $D/$BASE.pusch_crc.jsonl ($(wc -l < "$D/$BASE.pusch_crc.jsonl") TBs)"
    fi

    # per-TB DL HARQ-ACK log (Fix B twin) — joins to swap by slot; DL BLER = count(ack==0)/count(all)
    if [ -s "$DL" ]; then
      sudo cp "$DL" "$D/$BASE.dl_harq.jsonl"; sudo chown "$USER" "$D/$BASE.dl_harq.jsonl"
      echo ">> saved DL HARQ : $D/$BASE.dl_harq.jsonl ($(wc -l < "$D/$BASE.dl_harq.jsonl") TBs)"
    fi

    # gNB metrics TABLE slice (mark -> now), same BASE naming (Fix A). Join by time; RNTI hex here, decimal in swap/crc.
    if [ -s "$GNB_TABLE" ]; then
      TBL_START=$(( $(cat "$TBLPOS" 2>/dev/null || echo 0) + 1 ))
      sed -n "${TBL_START},\$p" "$GNB_TABLE" > "$D/$BASE.gnb_table.log"
      echo ">> saved gNB table: $D/$BASE.gnb_table.log ($(wc -l < "$D/$BASE.gnb_table.log") lines)"
    else
      echo "WARNING: \$GNB_TABLE ($GNB_TABLE) empty/missing — launch the gNB wrapped (script|ts|tee ~/gnb_ab.log, press 't')." >&2
    fi

    # ---- (2-3) swapping analyses (swap.jsonl only) ----
    if [ -s "$D/$BASE.swap.jsonl" ]; then
      python3 "$REPO/tools/plot_outage.py" "$D/$BASE.swap.jsonl" \
              --outdir "$P" -o "${BASE}_outage.png" --min-users "${NUM_USERS:-3}" --label "$BASE" || true
      python3 "$REPO/tools/plot_timing.py" "$D/$BASE.swap.jsonl" \
              -o "$P/${BASE}_timing" --label "$BASE" || true

      # ---- (4) NEW: CSI-currency + parsimonious margin-guard + decision-cadence ----
      # Writes ${BASE}_currency.png/.pdf + a .txt sidecar carrying the full run
      # config (MCS, occupancy, swap period, policy, epsilon) for cross-run compare.
      python3 "$REPO/tools/swap_currency.py" "$D/$BASE.swap.jsonl" \
              -o "$P/${BASE}_currency.png" \
              --min-users "${NUM_USERS:-4}" --rus-per-user "$RUS_PER_USER" \
              --rbs-per-ru "$RBS_PER_RU" --n-prb "$N_PRB" ${MCS:+--mcs "$MCS"} \
              $SWAP_FILTERS \
              ${SPEED:+--speed "$SPEED"} --label "$BASE" --note "$NOTE" || true
    fi

    # ---- (5) measured first-tx DL BLER (dl_harq joined to swap by slot) ----
    # first-tx (nof_retxs==0) + DTX-excluded (status) BLER vs WEAKEST-RBG gain,
    # per-user + pooled (offset check), and weakest-RBG-gain outage CCDF / A-B
    # measured weakest-user BLER. Ignore-policy via $SWAP_FILTERS (set above).
    if [ -s "$D/$BASE.dl_harq.jsonl" ] && [ -s "$D/$BASE.swap.jsonl" ]; then
      python3 "$REPO/tools/swap_bler.py" "$D/$BASE.dl_harq.jsonl" \
              --swap "$D/$BASE.swap.jsonl" -o "$P/${BASE}_bler.png" \
              --min-users "${NUM_USERS:-4}" --rus-per-user "$RUS_PER_USER" \
              --rbs-per-ru "$RBS_PER_RU" --n-prb "$N_PRB" ${MCS:+--mcs "$MCS"} \
              $SWAP_FILTERS \
              ${SESSIONS:+--sessions "$SESSIONS"} \
              ${SPEED:+--speed "$SPEED"} --label "$BASE" --note "$NOTE" || true
    fi
    
    # ---- AMC throughput / reliability by policy (none/WRF/WUF/GGM) ----
    # Joins dl_harq (per-TB mcs/ack) to swap (policy/buffer) by time. Per-user,
    # per-policy goodput + first-tx BLER + mean MCS, OLLA convergence, full-buffer
    # check. Uses the flow's ue_sessions.json for rnti->user grouping when present.
    if [ -s "$D/$BASE.swap.jsonl" ] && [ -s "$D/$BASE.dl_harq.jsonl" ]; then
      python3 "$REPO/tools/eval_amc_throughput.py" \
              --swap   "$D/$BASE.swap.jsonl" \
              --dlharq "$D/$BASE.dl_harq.jsonl" \
              --out-prefix "$P/${BASE}_amc" \
              ${SESSIONS:+--sessions "$SESSIONS"} || true
    fi

    # ---- (6) HEAVY: all-algorithm comparison — run LAST so the fast results
    # (BLER, currency, outage) land first and are readable while this grinds the
    # exhaustive_maxmin optimum on every slot. -> ${BASE}_algocmp.{png,pdf,txt,jsonl}
    if [ -s "$D/$BASE.swap.jsonl" ]; then
      python3 "$REPO/tools/compare_algorithms.py" "$D/$BASE.swap.jsonl" \
              -o "$P/${BASE}_algocmp" --min-users "${NUM_USERS:-3}" --label "$BASE" --no-zoom || true
    fi

    cd "$REPO"
    git add "$D" tools/
    # Keep large / raw / derivable artifacts LOCAL-ONLY.
    git reset -q -- "$D/$BASE.rb.jsonl.gz" \
                    "$D/$BASE.cfr.jsonl.gz" \
                    "$D/$BASE.jsonl" \
                    "$D/$BASE.gnb_srs_test.log.gz" \
                    "$D/$BASE.swap.jsonl" \
                    "$D/$BASE.gnb_table.log" \
                    "$D/$BASE.pusch_crc.jsonl" \
                    "$D/$BASE.dl_harq.jsonl" \
                    "$P/${BASE}_algocmp.jsonl" 2>/dev/null || true
    git commit -m "swap dataset: $BASE — $NOTE"
    git pull --rebase --autostash && git push && echo "PUSH OK" || { echo "PUSH FAILED — commit is local only"; exit 1; }
    echo "saved + pushed: $BASE  (datasets/$SUB/$NAME)"
    ;;

  *) echo "usage: csi_run_swap.sh start | csi_run_swap.sh mark | csi_run_swap.sh save <name> [note]"; exit 1 ;;
esac
