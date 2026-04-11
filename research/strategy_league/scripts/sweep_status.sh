#!/usr/bin/env bash
# Quick status check for the full sweep
cd "$(dirname "$0")/.."

echo "═══ Strategy League Sweep Status — $(date -u '+%Y-%m-%d %H:%M:%S UTC') ═══"

# Check if sweep is running
PIDS=$(pgrep -f "run_full_sweep.sh" 2>/dev/null)
BT_PID=$(pgrep -f "sl_backtest_run.py" 2>/dev/null)
if [ -n "$PIDS" ]; then
    echo "  Sweep process: RUNNING (PIDs: $PIDS)"
elif [ -n "$BT_PID" ]; then
    echo "  Backtest runner: RUNNING (PID: $BT_PID)"
else
    echo "  Sweep process: NOT RUNNING"
fi

# DB stats
python3 -c "
import sqlite3, sys
con = sqlite3.connect('results/sl_results.db')

total = con.execute('SELECT COUNT(*) FROM runs').fetchone()[0]
target = 2420
pct = 100.0 * total / target

print(f'  Progress: {total}/{target} runs ({pct:.1f}%)')
print(f'  Remaining: {target - total}')

# Per-strategy breakdown
print()
print('  Strategy   Done/220  Last Config    Last Window  Last Sharpe')
print('  ' + '-'*65)
rows = con.execute('''
    SELECT strategy, COUNT(*),
           MAX(config), MAX(wf_window),
           (SELECT sharpe FROM runs r2
            WHERE r2.strategy=r1.strategy
            ORDER BY r2.id DESC LIMIT 1) as last_sharpe
    FROM runs r1 GROUP BY strategy ORDER BY strategy
''').fetchall()
for r in rows:
    sid, cnt, last_cfg, last_win, last_sh = r
    sh_str = f'{last_sh:.3f}' if last_sh is not None else 'N/A'
    print(f'  {sid:8s}   {cnt:3d}/220   {last_cfg:14s} {last_win:12s} {sh_str}')

# Error check: any configs with 0 trades?
zeros = con.execute('SELECT COUNT(*) FROM runs WHERE n_trades=0').fetchone()[0]
if zeros:
    print(f'\n  ⚠ WARNING: {zeros} runs with 0 trades')

con.close()
"

# Last 5 lines of log
echo ""
echo "  Last log lines:"
tail -5 /tmp/sl_full_sweep_*.log 2>/dev/null | sed 's/^/    /'
