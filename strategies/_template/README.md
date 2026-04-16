# Strategy template

Minimal skeleton for a new NautilusTrader strategy. Not a live strategy — not discovered by the runner.

## Usage

1. Copy the directory:
   ```
   cp -r strategies/_template strategies/S<N>/S<N>_<Slot>_Binance
   ```
2. Rename `MyStrategy_NT.py` to the bare strategy name (no `S<N>_` or `Copy_` prefix):
   ```
   MyStrategy_NT.py → <StrategyName>_NT.py
   ```
3. Rename the classes inside: `MyNTStrategy` → `<StrategyName>_NTStrategy`, `MyNTConfig` → `<StrategyName>_NTConfig`.
4. Update `config.yaml` `strategy_path` / `config_path` to reference the renamed module + classes. The string before the colon is the Python module name **without the `.py` extension**.
5. Pick the `account` (`futures` / `spot` / `dual`).
6. Fill in `strategy:` parameters; leave flags (`seq_recovery_enabled`, `risk_state_persistence_enabled`, `margin_gate_enabled`) off until you have a canary.
7. Before first live run, work through [../../STRATEGY_CHECKLIST.md](../../STRATEGY_CHECKLIST.md).

## Naming invariants (enforced by tests)

- **Bare module name** — no `S<N>_` prefix, no `Copy_` prefix. The `S<N>` number is only in the folder name.
- **One module per slot** — no siblings with divergent fixes. Pre-existing `Copy_*.py` files live in `<slot>/archived/` and are not imported.
- **YAML `strategy_path` / `config_path` match the module** — regression tests in `tests/test_s<N>_*_regressions.py` fail if these drift.
- **Class defaults match YAML** — `initial_equity` (or `notional_usdt`) in the `StrategyConfig` class must equal the deployed YAML value. Guarded by `test_runtime_config_visibility.py` in the Dev repo (BUG-CONFIG-VIS-001).
