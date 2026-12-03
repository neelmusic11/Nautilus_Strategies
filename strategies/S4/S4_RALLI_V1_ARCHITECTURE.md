# S4 Ralli V1 Architecture

Evidence date: 2026-06-06.

This document covers live NT-v3 service `s4-ralli-v1` / container `nt-v3-s4-ralli-v1`, strategy id `s4_ralli_v1_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/s4-ralli-v1.yml`
- Strategy config: `strategy_config.yaml`
- Strategy code: `RalliV1_NT.py`
- Strategy core files: `core/config.py`, `core/decisions.py`, `core/indicators.py`, `core/signals.py`
- Imported shared modules: `boot_checks`, `daily_kill`, `daily_pnl_kill_mixin`, `futures_risk`, `hard_floor_stop`, `indicator_health`, `nui_pg_wiring`, `order_lifecycle_mixin`, `position_id`, `position_metadata_mixin`, `risk_state`, `sl_gate_mixin`
- Docker state observed 2026-06-06: `nt-v3-s4-ralli-v1` was `Up 21 hours (healthy)`

## Runtime Topology

```text
nt-v3-s4-ralli-v1
  |
  +-- /shared/master_data.sqlite -> /mnt/data/master_data.sqlite
  +-- run.py --demo --config S4/.../strategy_config.yaml
        |
        +-- config section `config:` -> RalliV1_NTConfig
        +-- Binance futures clients
        +-- Redis MessageBus with 60m autotrim
        +-- NUIBridgeActor
        +-- RalliV1_NTStrategy
              |
              +-- core.indicators
              +-- core.decisions
              +-- shared operational mixins
```

## Config Contract

S4 is one of the configs using top-level `config:` rather than `strategy:`. Its runner fields resolve to `RalliV1_NT:RalliV1_NTStrategy` and `RalliV1_NT:RalliV1_NTConfig`.

The strategy is long-only 5m EWO dip-buy with HMA50-based exits. Configured signal parameters include buy/sell EMA windows, low/high offsets, EWO thresholds, RSI thresholds, stoploss, ROI tiers, custom stop tightening, G-VWAP fields disabled by default, daily kill, hard floor, position id prefix `S4-RALLI-`, and `paper_mode: false`.

## Strategy Components

```text
RalliV1_NTConfig
S4EntryMetadata
_SymState
RalliV1_NTStrategy
  -> DailyPnLKillMixin
  -> OrderLifecycleMixin
  -> PositionMetadataMixin
  -> SLGateMixin
  -> Strategy

core.indicators
  -> EMA buy/sell/50/100/200
  -> HMA(50)
  -> SMA(9)
  -> RSI(14), RSI(4), RSI(20)
  -> EWO(50, 200, divisor='low')

core.decisions
  -> evaluate_entry()
  -> evaluate_exit()
```

## Signal Flow

```text
5m pair bar
  |
  +--> _update_pair_5m
  +--> IndicatorRegistry update
  +--> _process_5m_bar
        |
        +--> all indicators ready?
        +--> evaluate_exit if position open
        +--> evaluate_entry if flat
              |
              +-- universal RSI(4) gate: 4 < rsi_4 < 35
              +-- close < ema_sell * high_offset
              +-- Group A when ema_buy < ema_100:
              |     A1/A2/A3
              +-- Group B when ema_buy >= ema_100:
                    B1/B2/B3
```

The EWO divisor is explicitly `low` in `core/indicators.py` and is marked critical in the YAML. Entry priority is A1/A2/A3 or B1/B2/B3 depending on EMA regime. Exit priority in `core/decisions.py` is stop/custom stop, ROI tier, then signal.

## Risk And Operations

- Cold-start preload uses `_required_preload_bar_specs`, `_preload_bar_callback`, and `_run_cold_start_preload`.
- BNB burn preflight runs through `assert_bnb_burn_disabled`.
- `DailyPnLKillMixin` and `get_strategy_realized_pnl_today` provide daily loss controls.
- Hard floor cancellation is wired into force-exit and close paths.
- `risk_state.load_peak` can rehydrate daily-kill peak baseline if enabled.
- `nui_pg_wiring` initializes NUI client/PG writer and force-exit callback.
- UPNL stream is disabled in YAML because this strategy does not subscribe mark prices or quote ticks.
- Docker health checks `/tmp/ralliv1_5m_health` under 600 seconds.

## Complete Module Inventory

Runtime/container modules: `strategies.d/s4-ralli-v1.yml`, container `nt-v3-s4-ralli-v1`, `run.py`, Binance futures clients, Redis MessageBus, NUIBridgeActor, SDK mount, sidecar/ops mount, SQLite cold-start mount, PG/Binance/Telegram secrets, health file `/tmp/ralliv1_5m_health`.

Static source imports in `RalliV1_NT.py`:

```text
stdlib: logging, time, collections.deque, dataclasses.dataclass/field,
        pathlib.Path, typing.Optional
Nautilus: Bar, BarSpecification, BarType, BarAggregation, OrderSide,
          PositionSide, PriceType, TimeInForce, InstrumentId, PositionId, Strategy
shared: BootCheckError, assert_bnb_burn_disabled, get_strategy_realized_pnl_today,
        DailyPnLKillMixin, get_strategy_equity, cancel_hard_floor_stop,
        IndicatorRegistry, init_nui_and_pg, register_force_exit_callback,
        OrderLifecycleMixin, build_hedging_position_id, PositionMetadataMixin,
        load_peak, SLGateMixin
local core: RalliV1_NTConfig, S4EntryMetadata, evaluate_entry, evaluate_exit,
            register_pair_with_registry
```

Core module details:

```text
core/config.py: RalliV1_NTConfig, S4EntryMetadata, all default parameters
core/indicators.py: build_pair_indicators(), register_pair_with_registry()
core/decisions.py: evaluate_entry(), evaluate_exit()
core/signals.py: present but empty; no active exports observed
```

Config-key inventory: runner fields, all NT futures/Redis keys, all `config.*` signal/ROI/custom-stop/gate/G-VWAP/runtime keys, and all `nui.*` keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

5m pair bar
  |
  +--> on_bar()
        |
        +-- _on_pair_5m(canon, _SymState, bar)
        +-- _update_pair_5m()
        |     +-- EMA buy/sell/50/100/200
        |     +-- HMA50
        |     +-- SMA9
        |     +-- RSI14/RSI4/RSI20
        |     +-- EWO(50,200, divisor=low)
        |
        +-- _process_5m_bar()
              |
              +-- _all_5m_indicators_ready()
              +-- evaluate_exit() if open
              |     +-- effective stop/custom SL
              |     +-- ROI table
              |     +-- signal exit
              |
              +-- evaluate_entry() if flat
                    +-- RSI4 universal gate
                    +-- close below ema_sell * high_offset
                    +-- Group A/B branch by ema_buy vs ema_100
                    +-- A1/A2/A3 or B1/B2/B3 tag
                    +-- _g1_ok/_g9_ok/_rc1_ok/_sl_entry_blocked
                    +-- DailyPnLKillMixin/capacity
                    +-- _open_position(tag)

ORDER FLOW

_open_position()
  |
  +-- build_hedging_position_id(prefix=S4-RALLI-)
  +-- quantity sizing from equity/cache
  +-- order_factory.market(BUY)
  +-- register S4EntryMetadata
  +-- submit_order(position_id)
        |
        +-- on_order_filled: finalize metadata, PG/NUI open
        +-- on_order_rejected: _on_entry_rejected() resets _SymState

_close_position()
  |
  +-- cancel_hard_floor_stop()
  +-- order_factory.market(SELL)
  +-- submit_order()
  +-- fill: close PG/NUI row, detach metadata
```

## Diagram 1 - Strategy Logic Diagram

```text
+--------------------------+
| START on_start           |
+--------------------------+
            |
            v
+--------------------------+
| Init OLM/metadata/SLGate |
| Daily kill baseline      |
| BNB burn preflight       |
| NUI/PG bootstrap         |
+--------------------------+
            |
            v
+--------------------------+
| Resolve universe         |
| blacklist LUNA,LUNC,     |
| USTC,BNB                 |
| Subscribe pair 5m LAST   |
| Subscribe BTC 1h LAST    |
| for SLGate only          |
+--------------------------+
            |
            v
+--------------------------+
| Cold-start preload       |
| BTC 1h bars=4800         |
| pair 5m bars=200         |
| no orders during preload |
+--------------------------+
            |
            v
+--------------------------+
| on_bar current closed 5m |
+--------------------------+
            |
            v
+--------------------------+
| Update indicators        |
| EMA buy=EMA14 close      |
| EMA sell=EMA24 close     |
| EMA50/100/200 close      |
| HMA50 close              |
| SMA9 close               |
| RSI14/4/20 Wilder        |
| EWO=(EMA50-EMA200)/low*100|
| quote_vol=close*volume   |
+--------------------------+
            |
            v
      +----------------+
      | Preloading?    |
      +----------------+
      |YES        |NO
      v           v
   +------+  +----------------+
   | END  |  | Position open? |
   +------+  +----------------+
             |YES       |NO
             v          v
+------------------------------+ +----------------------------+
| EXIT PRIORITY 1              | | bar_count_5m >= 200?      |
| profit=(C-entry)/entry       | +----------------------------+
| bars_held=bar_count-entrybar | |NO             |YES
| eff_stop=0.005 when          | v               v
| bars_held>=28 AND            | +----------+ +----------------------+
| profit<0.001                 | | END bar  | | All indicators ready?|
| else eff_stop=0.30           | +----------+ +----------------------+
+------------------------------+              |NO        |YES
             |                                 v          v
             v                              +------+ +----------------------+
+------------------------------+            | END  | | G9/RC1 pass?        |
| C <= entry*(1-eff_stop)?     |            | bar  | | G9 projected daily  |
+------------------------------+            +------+ | notional >=1000000 |
|YES              |NO                                 +----------------------+
v                 v                                  |NO        |YES
+---------------+ +------------------------------+   v          v
| SELL market    | | EXIT PRIORITY 2              | +------+ +----------------------+
| IOC reduce_only| | ROI table sorted descending  | | END  | | SLGate/daily pass?  |
| reason=stop or | | bars>=201 profit>=0.000      | | bar  | | daily threshold=0.08|
| custom_sl      | | bars>=87 profit>=0.018       | +------+ +----------------------+
+---------------+ | bars>=40 profit>=0.032       |          |NO        |YES
                  | bars>=0 profit>=0.040        |          v          v
                  +------------------------------+       +------+ +----------------------+
                  |YES              |NO                  | END  | | Open count < 10?    |
                  v                 v                   | bar  | +----------------------+
           +---------------+ +------------------------------+  |NO        |YES
           | SELL market    | | EXIT PRIORITY 3              |  v          v
           | reason=roi     | | signal exit                  | +------+ +----------------------+
           +---------------+ | exit_a OR exit_b, not suppress| | END  | | Entry filters       |
                             +------------------------------+ | bar  | | rsi4 and EMA sell   |
                             |YES              |NO            +------+ +----------------------+
                             v                 v                       |
                      +---------------+ +-----------+                   v
                      | SELL market   | | HOLD      |        +------------------------+
                      | reason=signal | | END bar   |        | rsi4 current bar       |
                      +---------------+ +-----------+        | 4 < RSI4 < 35?        |
                                                            +------------------------+
                                                            |NO          |YES
                                                            v            v
                                                         +------+ +----------------------+
                                                         | END  | | C < EMA24*0.991?   |
                                                         | bar  | +----------------------+
                                                         +------+ |NO        |YES
                                                                  v          v
                                                               +------+ +----------------------+
                                                               | END  | | EMA14 < EMA100?    |
                                                               | bar  | +----------------------+
                                                               +------+ |YES       |NO
                                                                        v         v
                                                           +----------------+ +----------------+
                                                           | Group A branch | | Group B branch |
                                                           | require        | | no SMA9 guard  |
                                                           | SMA9 < EMA14   | |                |
                                                           +----------------+ +----------------+
                                                                    |                  |
                                                                    v                  v
                                                           +----------------+ +----------------+
                                                           | A signal OR    | | B signal OR    |
                                                           | priority A1>A2 | | priority B1>B2 |
                                                           | >A3            | | >B3            |
                                                           +----------------+ +----------------+
                                                                    |                  |
                                                                    +--------+---------+
                                                                             |
                                                                             v
                                                                    +----------------+
                                                                    | Entry tag?     |
                                                                    +----------------+
                                                                    |NO       |YES
                                                                    v         v
                                                                 +------+ +------------------+
                                                                 | END  | | BUY market IOC   |
                                                                 | bar  | | HEDGING pid      |
                                                                 +------+ +------------------+
```

```text
STRATEGY LOGIC EXTENSION - ENTRY SIGNALS

+------------------------------+
| Group A precondition         |
| EMA14 < EMA100 AND           |
| SMA9 < EMA14                 |
+------------------------------+
             |
             v
+------------------------------+  +------------------------------+  +------------------------------+
| A1                           |  | A2                           |  | A3                           |
| C < EMA14 * 0.975            |  | C < EMA14 * 0.955            |  | C < EMA14 * 0.975            |
| EWO > 2.327                  |  | EWO > -2.327                 |  | EWO < -20.988                |
| RSI14 < 45                   |  | RSI14 < 45                   |  | all current closed 5m bar    |
| all current closed 5m bar    |  | RSI14 < 25                   |  +------------------------------+
+------------------------------+  | all current closed 5m bar    |
                                  +------------------------------+

+------------------------------+
| Group B precondition         |
| EMA14 >= EMA100              |
+------------------------------+
             |
             v
+------------------------------+  +------------------------------+  +------------------------------+
| B1                           |  | B2                           |  | B3                           |
| C < EMA14 * 0.975            |  | C < EMA14 * 0.955            |  | C < EMA14 * 0.975            |
| EWO > 2.327                  |  | EWO > -2.327                 |  | EWO < -20.988                |
| RSI14 < 60                   |  | RSI14 < 60                   |  | all current closed 5m bar    |
| all current closed 5m bar    |  | RSI14 < 25                   |  +------------------------------+
+------------------------------+  | all current closed 5m bar    |
                                  +------------------------------+
```

```text
STRATEGY LOGIC EXTENSION - SIGNAL EXIT

+------------------------------+
| exit_a                       |
| HMA50 > EMA100               |
| C > SMA9                     |
| C > EMA24 * 0.997            |
| RSI4 > RSI20                 |
+------------------------------+
             |
             v
+------------------------------+
| exit_b                       |
| C < EMA100                   |
| C > EMA24 * 0.991            |
| RSI4 > RSI20                 |
+------------------------------+
             |
             v
+------------------------------+
| suppress                     |
| RSI14 < 45 AND HMA50>EMA100  |
+------------------------------+
             |
             v
       +------------------------+
       | (exit_a OR exit_b) AND |
       | NOT suppress?          |
       +------------------------+
       |YES          |NO
       v             v
+---------------+ +-----------+
| SELL signal   | | HOLD      |
+---------------+ +-----------+

+------------------------------+
| No partial exits in code      |
| No take-profit limit order    |
| ROI exits are software market |
| exits at next evaluated 5m bar|
| Price gap through stop exits  |
| by market SELL on bar close   |
+------------------------------+
```

## Diagram 2 - Signal And System Flow Diagram

```text
+----------------------+ raw bars +------------------+ normalized +----------------------+
| Binance USDT-M feed  | -------> | Binance adapter  | ---------> | NT DataEngine       |
| pair 5m LAST         |          | symbol map 1000* |            | BarType 5-MIN-LAST  |
| BTC 1h LAST          |          |                  |            | BTC gate BarType    |
+----------------------+          +------------------+            +----------------------+
          |                               |                                    |
          | mark/position events          | execution reports                  | routed bars
          v                               v                                    v
+----------------------+        +--------------------+              +----------------------+
| latest mark cache    |        | ExecutionEngine    |              | RalliV1 on_bar       |
| for equity/uPnL      |        | lifecycle events   |              | no resampling        |
+----------------------+        +--------------------+              +----------------------+
                                                                               |
                              +------------------------------------------------+------------------+
                              |                                                                   |
                              v                                                                   v
                    +----------------------+                                          +----------------------+
                    | BTC 1h SLGate state  |                                          | Pair 5m indicators   |
                    | SMA4800 and shared   |                                          | EMA/HMA/SMA/RSI/EWO |
                    | S13/S14/G2/etc       |                                          | quote volume buffer |
                    +----------------------+                                          +----------------------+
                                                                                                 |
                                                                                                 | signal or exit intent
                                                                                                 v
+----------------------+ warmup +----------------------+                         +----------------------+
| PG/SQLite candles    | -----> | Cold-start preload   | ----------------------> | Same indicator state |
| BTC 1h and pair 5m   |        | _preloading=True     |                         | no live orders       |
+----------------------+        +----------------------+                         +----------------------+
                                                                                                 |
                                                                                                 v
+----------------------+ equity +----------------------+ sized qty              +----------------------+
| Portfolio/cache      | -----> | Risk/position gates  | ---------------------> | OrderFactory        |
| positions_open       |        | max_open_trades=10   |                        | market IOC          |
+----------------------+        | daily kill=8 percent |                        +----------------------+
                                +----------------------+                                  |
                                                                                          | submit_order
                                                                                          v
                                                                                +----------------------+
                                                                                | Binance exchange    |
                                                                                | BUY entry           |
                                                                                | SELL reduce_only    |
                                                                                +----------------------+
                                                                                          |
                                                                                          | fills/rejects/cancel/expire
                                                                                          v
                                                                                +----------------------+
                                                                                | Fill handlers       |
                                                                                | entry/exit context  |
                                                                                | hard-floor updates  |
                                                                                +----------------------+
                                                                                          |
                                                    +-------------------------------------+------------------+
                                                    |                                                        |
                                                    v                                                        v
                                         +----------------------+                             +----------------------+
                                         | Position metadata    |                             | PG/NUI reporting     |
                                         | tag, entry_price,    |                             | open/close/PnL       |
                                         | bar_count, canon     |                             +----------------------+
                                         +----------------------+
                                                    |
                                                    | gates new entries by cache/open count
                                                    v
                                         +----------------------+
                                         | Next 5m bar goes to  |
                                         | position branch      |
                                         +----------------------+
```

```text
SIGNAL FLOW EXTENSION - ORDER MANAGEMENT AND RESTART

+--------------------------+
| Entry order              |
| type=market IOC BUY      |
| trigger=entry tag A/B    |
| size_usdt=initial_equity |
| /max_open_trades*(1-fee) |
| qty=size_usdt/price      |
| instrument.make_qty      |
| position_id prefix       |
| S4-RALLI-...-LONG        |
+--------------------------+
           |
           v
+--------------------------+
| Entry fill               |
| attach S4EntryMetadata   |
| record_open PG/NUI       |
| shared handler submits   |
| hard floor stop          |
| floor_pct=0.12           |
+--------------------------+
           |
           v
+--------------------------+
| Partial fills            |
| fill handler updates     |
| metadata and hard-floor  |
| coverage per fill        |
+--------------------------+
           |
           v
+--------------------------+
| Exit order               |
| type=market IOC SELL     |
| reduce_only=True         |
| trigger=stop/custom/ROI/ |
| signal/force exit        |
| cancel hard-floor first  |
+--------------------------+
           |
           v
+--------------------------+
| Exit fill cleanup        |
| detach metadata          |
| log close to PG/NUI      |
| update daily kill source |
+--------------------------+
           |
           v
+--------------------------+
| Restart/reconnect        |
| on_load restores metadata|
| NT cache positions_open  |
| is canonical for live    |
| open-position count      |
+--------------------------+
```

## Data Boundary

- Current supported cadence: 5m pair bars and BTC 1h for gate state.
- Runtime sources: Binance live futures bars; SQLite cold-start preload; dynamic discovery in `on_start`; Redis MessageBus; PG/NUI reporting.
- Consumer required cadence: 5m strategy loop plus 3 minute NUI heartbeat.
- Known boundary gaps from evidence: no live data timestamp audit was performed; the doc is based on code/config and Docker state.

## Phase 3 Strategy-Accounting Hook — 2026-10-29

At source commit `7de4d936`, `_open_position` keeps the existing Ralli readiness and margin checks first, then runs the shared frozen-allocation comparison and records a shadow `ENTRY_INTENT` before its pre-submit shadow state, pending-entry registration, and submit. `STRATEGY_ACCOUNTING_MODE` defaults to `off`; shadow failures restore/preserve the existing path, do not block, and do not change the `initial_equity / max_open_trades` submitted quantity. Exits/reductions are unchanged. Exact fill/commission and complete isolated funding-leg evidence is emitted through the shared bridge without symbol/time ownership inference. The runner was not recreated at the deployment checkpoint, so no active/soaked display or enforcement is claimed.
