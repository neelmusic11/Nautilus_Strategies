#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════════════════
# Strategy League — Full CFG-0 Baseline Sequential Runner
# Runs all remaining strategy/window combos based on what's already in sl_results.db.
# G9 pre-filter always ON ($1M daily notional, 90d lookback).
#
# Usage: nohup bash run_all_remaining.sh > /tmp/sl_baseline_run.log 2>&1 &
# ══════════════════════════════════════════════════════════════════════════════
set -uo pipefail

cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"
RUNNER="sl_backtest_run.py"
LOG="/tmp/sl_cfg0_baseline_$(date -u +%Y%m%d_%H%M%S).log"

exec > >(tee -a "$LOG") 2>&1

echo "══════════════════════════════════════════════════════════════════"
echo "  Strategy League — CFG-0 Baseline Full Sweep (Sequential)"
echo "  Started: $(date -u '+%Y-%m-%d %H:%M:%S UTC')"
echo "  Log: $LOG"
echo "══════════════════════════════════════════════════════════════════"

ALL_WINDOWS="W1 W2 W3 W4 W5 W6 W7 W8 W9"

# Helper: find missing windows for a strategy
get_missing_windows() {
    local sid="$1"
    local done_windows
    done_windows=$($PYTHON -c "
import sqlite3
con = sqlite3.connect('../results/sl_results.db')
rows = con.execute(\"SELECT wf_window FROM runs WHERE strategy='${sid}' AND config='CFG-0'\").fetchall()
print(' '.join(r[0] for r in rows))
con.close()
" 2>/dev/null || echo "")

    local missing=""
    for w in $ALL_WINDOWS; do
        if ! echo "$done_windows" | grep -qw "$w"; then
            missing="$missing $w"
        fi
    done
    echo "$missing"
}

# 5m strategies first (most data, highest priority)
# Order: SL-08 (1 window), SL-04 (5 windows), then full 9-window runs
STRATEGIES_5M=("SL-08" "SL-04" "SL-07" "SL-09" "SL-10" "SL-06" "SL-11")

for SID in "${STRATEGIES_5M[@]}"; do
    MISSING=$(get_missing_windows "$SID")
    if [ -z "$MISSING" ]; then
        echo "  ${SID}: all windows complete — skipping"
        continue
    fi

    echo ""
    echo "━━━ ${SID} ━━━ $(date -u '+%H:%M:%S UTC') ━━━━━━━━━━━━━━━━━━━━━━━━"
    echo "  Missing windows:$MISSING"
    $PYTHON "$RUNNER" --strategy "$SID" --config CFG-0 --window $MISSING --log-level ERROR
    EXIT_CODE=$?
    if [ $EXIT_CODE -ne 0 ]; then
        echo "  ⚠ ${SID} exited with code $EXIT_CODE — continuing"
    fi
    echo "  ${SID} done at $(date -u '+%H:%M:%S UTC')"
done

# SL-05 (15m) — runs last since it may need separate 15m data download
echo ""
echo "━━━ SL-05 ━━━ $(date -u '+%H:%M:%S UTC') ━━━━━━━━━━━━━━━━━━━━━━━━"
MISSING=$(get_missing_windows "SL-05")
if [ -z "$MISSING" ]; then
    echo "  SL-05: all windows complete — skipping"
else
    echo "  Missing windows:$MISSING"
    $PYTHON "$RUNNER" --strategy SL-05 --config CFG-0 --window $MISSING --log-level ERROR
    EXIT_CODE=$?
    if [ $EXIT_CODE -ne 0 ]; then
        echo "  ⚠ SL-05 exited with code $EXIT_CODE"
    fi
    echo "  SL-05 done at $(date -u '+%H:%M:%S UTC')"
fi

echo ""
echo "══════════════════════════════════════════════════════════════════"
echo "  CFG-0 Baseline Suite complete: $(date -u '+%Y-%m-%d %H:%M:%S UTC')"
echo "══════════════════════════════════════════════════════════════════"

# Print final report
echo ""
$PYTHON "$RUNNER" --report
