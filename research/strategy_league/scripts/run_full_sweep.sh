#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════════════
# Strategy League — V2 Full Gate Attribution Sweep (Optimised)
#
# Runs all 11 strategies × 22 configs × 10 windows (W1-W9 + FULL).
# Uses --sweep mode: window-first ordering so the catalog is built ONCE per
# (strategy, window) and reused across all 22 configs.  Skips any
# (strategy, config, window) already in sl_results.db — safe to restart.
#
# Usage: nohup bash run_full_sweep.sh > /tmp/sl_full_sweep.log 2>&1 &
# ══════════════════════════════════════════════════════════════════════════════
set -uo pipefail

cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"
RUNNER="sl_backtest_run.py"
LOG="/tmp/sl_full_sweep_$(date -u +%Y%m%d_%H%M%S).log"

exec > >(tee -a "$LOG") 2>&1

echo "══════════════════════════════════════════════════════════════════"
echo "  Strategy League — V2 Full Gate Attribution Sweep (Optimised)"
echo "  Started: $(date -u '+%Y-%m-%d %H:%M:%S UTC')"
echo "  Log: $LOG"
echo "  Mode: --sweep (window-first, catalog reuse, auto-skip existing)"
echo "══════════════════════════════════════════════════════════════════"

# All strategies ordered by runtime (fastest first for early results)
# Batch 1: 1d (trivial)
# Batch 2: fast 5m/15m
# Batch 3: medium 5m
# Batch 4: heavy 5m

STRATEGIES=(
    # Batch 1 — 1d (~24 min total)
    "SL-01" "SL-02" "SL-03"
    # Batch 2 — fast (~15h)
    "SL-11" "SL-05"
    # Batch 3 — medium 5m (~133h)
    "SL-07" "SL-09" "SL-10" "SL-06"
    # Batch 4 — heavy 5m (~135h)
    "SL-04" "SL-08"
)

TOTAL=${#STRATEGIES[@]}
IDX=0

for SID in "${STRATEGIES[@]}"; do
    IDX=$((IDX + 1))
    echo ""
    echo "╔══════════════════════════════════════════════════════════════════╗"
    echo "║  ${SID} (${IDX}/${TOTAL}) — $(date -u '+%Y-%m-%d %H:%M:%S UTC')"
    echo "╚══════════════════════════════════════════════════════════════════╝"

    $PYTHON "$RUNNER" --strategy "$SID" --sweep --window all+full --log-level ERROR
    EXIT_CODE=$?

    if [ $EXIT_CODE -ne 0 ]; then
        echo "  ⚠ ${SID} sweep exited with code $EXIT_CODE — continuing"
    fi
    echo "  ${SID} sweep done at $(date -u '+%H:%M:%S UTC')"
done

# ── Final report ──────────────────────────────────────────────────────────────
echo ""
echo "══════════════════════════════════════════════════════════════════"
echo "  V2 Full Sweep COMPLETE: $(date -u '+%Y-%m-%d %H:%M:%S UTC')"
echo "══════════════════════════════════════════════════════════════════"

echo ""
$PYTHON "$RUNNER" --report
