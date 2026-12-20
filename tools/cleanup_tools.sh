#!/bin/bash
# cleanup_tools.sh — move everything in tools/ that csi_run_swap.sh does NOT need
# into a sibling archive folder (nothing is deleted; move it back if you miss it).
#
#   ./cleanup_tools.sh            # DRY RUN: only shows what would move
#   ./cleanup_tools.sh --apply    # actually move
#
#   KEEP_OLD_PIPELINE=1 ./cleanup_tools.sh --apply   # also keep csi_run.sh and its helpers
set -e
TOOLS="${TOOLS:-$HOME/OCUDU/tools}"
ARCH="${ARCH:-$(dirname "$TOOLS")/tools_archive}"

# needed by csi_run_swap.sh (directly or by import)
KEEP=(
  csi_run_swap.sh
  rnti_map_from_gnblog.py correlate_rnti_imsi.py rb_to_ru.py
  plot_csi.py coherence_metrics.py plot_rbg_power.py plot_outage.py
  compare_algorithms.py swap_policies.py   # compare_algorithms imports swap_policies
  plot_timing.py
  tmsi_labels.json                          # optional label map, read if present
  cleanup_tools.sh
)
if [ "${KEEP_OLD_PIPELINE:-0}" = "1" ]; then
  KEEP+=(csi_run.sh metrics_suite.py swap_decision_quality.py plot_outage_epsilon.py)
fi

keep() { local f; for f in "${KEEP[@]}"; do [ "$f" = "$1" ] && return 0; done; return 1; }

cd "$TOOLS"
MOVE=()
for f in *; do
  [ "$f" = "__pycache__" ] && continue
  keep "$f" || MOVE+=("$f")
done

echo "tools dir : $TOOLS"
echo "KEEP (${#KEEP[@]}) : ${KEEP[*]}"
echo "MOVE (${#MOVE[@]}) -> $ARCH :"
printf '   %s\n' "${MOVE[@]}"
[ -d __pycache__ ] && echo "   __pycache__/  (deleted, regenerated automatically)"

if [ "$1" != "--apply" ]; then
  echo; echo "dry run only — rerun with --apply to do it"; exit 0
fi
mkdir -p "$ARCH"
for f in "${MOVE[@]}"; do mv -- "$f" "$ARCH/"; done
rm -rf __pycache__
echo; echo "done. tools/ now has: $(ls | tr '\n' ' ')"
