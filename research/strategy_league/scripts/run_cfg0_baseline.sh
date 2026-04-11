#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════════════
# Strategy League — CFG-0 Baseline Sequential Runner
# Runs all strategies SL-04 through SL-11 × W1-W9 sequentially.
# SL-01/02/03 already complete.  SL-04 W1 already complete.
# G9 pre-filter always ON ($1M daily notional, 90d lookback).
# ══════════════════════════════════════════════════════════════════════════════
set -uo pipefail

cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"
RUNNER="sl_backtest_run.py"
LOG="$(dirname "$0")/../results/cfg0_baseline_$(date -u +%Y%m%d_%H%M%S).log"

echo "══════════════════════════════════════════════════════════════════" | tee "$LOG"
echo "  Strategy League — CFG-0 Baseline Sweep (Sequential)"            | tee -a "$LOG"
echo "  Started: $(date -u '+%Y-%m-%d %H:%M:%S UTC')"                   | tee -a "$LOG"
echo "  Log: $LOG"                                                       | tee -a "$LOG"
echo "══════════════════════════════════════════════════════════════════" | tee -a "$LOG"

# Strategies to run: SL-05 through SL-11
# SL-04 is running separately (W2-W9 in progress)
STRATEGIES=("SL-05" "SL-06" "SL-07" "SL-08" "SL-09" "SL-10" "SL-11")

for SID in "${STRATEGIES[@]}"; do
    echo "" | tee -a "$LOG"
    echo "━━━ ${SID} ━━━ $(date -u '+%H:%M:%S UTC') ━━━━━━━━━━━━━━━━━━━━━━━━" | tee -a "$LOG"
    $PYTHON "$RUNNER" --strategy "$SID" --config CFG-0 --window all --log-level ERROR 2>&1 | tee -a "$LOG"
    EXIT_CODE=${PIPESTATUS[0]}
    if [ $EXIT_CODE -ne 0 ]; then
        echo "  ⚠ ${SID} exited with code $EXIT_CODE — continuing to next strategy" | tee -a "$LOG"
    fi
    echo "  ${SID} done at $(date -u '+%H:%M:%S UTC')" | tee -a "$LOG"
done

echo "" | tee -a "$LOG"
echo "══════════════════════════════════════════════════════════════════" | tee -a "$LOG"
echo "  Suite complete: $(date -u '+%Y-%m-%d %H:%M:%S UTC')"            | tee -a "$LOG"
echo "══════════════════════════════════════════════════════════════════" | tee -a "$LOG"

# Print final report
echo "" | tee -a "$LOG"
$PYTHON "$RUNNER" --report 2>&1 | tee -a "$LOG"
