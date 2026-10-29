# S6 AdaptiveTrend V11 HO Architecture

Evidence date: 2026-06-06.

This document covers live NT-v3 service `at-v11-ho` / container `nt-v3-at-v11-ho`, strategy id `at_v11_ho_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/at-v11-ho.yml`
- Strategy config: `at_v11_ho_nt_config.yaml`
- Strategy code: `AdaptiveTrendV11_NT.py`
- Imported shared modules: `futures_risk`, `hard_floor_stop`, `log_truth`, `daily_pnl_kill_mixin`, `order_lifecycle_mixin`, `sl_gate_mixin`, `order_sizing`, `position_id`, `position_metadata_mixin`, `risk_state`, `symbol_normalization`, `trade_logging`
- Docker state observed 2026-06-06: `nt-v3-at-v11-ho` was `Up 3 days (healthy)`

## Runtime Topology

```text
nt-v3-at-v11-ho
  |
  +-- run.py --demo --config S6/.../at_v11_ho_nt_config.yaml
        |
        +-- Binance USDT-M futures data/exec clients
        +-- timeout_connection: 300
        +-- Redis MessageBus -> cdc-translator
        +-- NUIBridgeActor
        +-- AdaptiveTrendV11_NTStrategy
              |
              +-- AdaptiveTrendV11HO research model
              +-- monthly calibration
              +-- dynamic subscriptions for plan symbols
              +-- long/short execution layer
```

## Config Contract

The YAML resolves `strategy_path` to `AdaptiveTrendV11_NT:AdaptiveTrendV11_NTStrategy`, `config_path` to `AdaptiveTrendV11_NT:AdaptiveTrendV11_NTConfig`, and account to `futures`.

The strategy is a futures trend strategy on `6h` bars with a seeded universe. Calibration loads wider history from SQLite/PG inside the code, while live subscriptions start from the configured seed and are updated from the monthly plan. Position limits are `max_long_trades: 10` and `max_short_trades: 5`. The HO variant adds AJ carry-gate parameters `carry_lo`, `carry_hi`, `carry_up`, and `carry_dn`.

The config explicitly states the fleet SLBT gate toggles are no-ops in S6 today because S6 has its own 4-state regime plus AJ carry gate.

## Strategy Components

```text
AdaptiveTrendV11_NTConfig
OpenPosition
_S6EntryMetadata
MonthPlan
EntrySignal / EntrySignalV2
ExitSignal
CalibrationResult
AbstractStrategy
AdaptiveTrendV11
AdaptiveTrendV11HO
AdaptiveTrendV11_NTStrategy
  -> DailyPnLKillMixin
  -> OrderLifecycleMixin
  -> PositionMetadataMixin
  -> SLGateMixin
  -> Strategy
```

Key moving methods include `setup_month_plan`, `check_entry_signal`, `compute_new_stop`, `should_exit`, `calibrate`, `compute_signals`, `compute_exits`, `size_position`, `on_start`, `on_bar`, `_calibrate`, `_process_entry`, `_compute_entry_weight`, `_submit_entry`, `_process_exit`, `_submit_exit`, `_load_all_history_for_calibration`, `_update_subscriptions_for_plan`, `_recover_open_positions_from_cache`, and `_handle_force_exit_command`.

## Signal And Calibration Flow

```text
startup / month boundary
  |
  +--> load all history for calibration
  +--> AdaptiveTrendV11HO.calibrate()
  +--> setup_month_plan()
  +--> MonthPlan symbols and directional weights
  +--> _update_subscriptions_for_plan()

6h bar
  |
  +--> update per-symbol bar buffers
  +--> if calibration due: rebuild plan
  +--> strategy.compute_signals()
  +--> strategy.compute_exits()
  +--> _process_exit for open positions
  +--> _process_entry for plan-approved signals
```

AdaptiveTrendV11 provides the base trend strategy interface and signal model. AdaptiveTrendV11HO specializes calibration and carry multiplier behavior. The execution wrapper converts the research-model signals into NT orders, hedge-mode position IDs, stop updates, and NUI/PG events.

## Risk And Operations

- Futures risk helpers set leverage, evaluate margin, and read strategy equity.
- `hard_floor_stop` helpers are imported, but current S6 config sets `hard_floor_pct: 0.0`; exchange hard-floor protection is disabled so ATR trailing remains the only strategy exit.
- Daily PnL kill exists as a mixin, but the YAML notes the fleet `daily_kill_threshold` is a no-op in S6 because S6 uses a -25% circuit breaker.
- `on_save`/`on_load` persist state; cache recovery reconstructs open positions.
- Mark-price handling updates uPnL and NUI overlays.
- Force-exit resolves operator payloads, PG rows, and NT cache positions.
- Docker health checks `/tmp/at_v11_ho_nt_health` under 25200 seconds.

## Complete Module Inventory

Runtime/container modules: `strategies.d/at-v11-ho.yml`, container `nt-v3-at-v11-ho`, `run.py`, Binance futures clients, Redis MessageBus, NUIBridgeActor, SDK mount, sidecar/ops mount, PG/Binance/Telegram secrets, health file `/tmp/at_v11_ho_nt_health`.

Static source imports in `AdaptiveTrendV11_NT.py`:

```text
stdlib: time, pathlib.Path, json, logging, sys, collections.deque/defaultdict,
        dataclasses.dataclass/field, abc.ABC/abstractmethod, itertools, re, warnings
third-party: numpy, pandas
Nautilus: StrategyConfig, unix_nanos_to_dt, TimeEvent, Bar, BarSpecification,
          BarType, MarkPriceUpdate, BarAggregation, OrderSide, PositionSide,
          PriceType, TimeInForce, OrderCanceled, OrderDenied, OrderExpired,
          OrderFilled, OrderRejected, InstrumentId, PositionId, Price, Strategy
shared: FuturesRiskError, configure, get_strategy_equity, set_symbol_leverage,
        submit_hard_floor_stop, cancel_hard_floor_stop, admit_cache_position,
        fetch_log_truth_keys, is_strategy_owned_position, DailyPnLKillMixin,
        OrderLifecycleMixin, SLGateMixin, quantize_qty_to_step,
        build_hedging_position_id, PositionMetadataMixin, load_halted,
        load_peak, save_halted, save_peak, to_futures_ticker,
        from_futures_ticker, record_open
```

Config-key inventory: runner fields, all NT futures/Redis/timeout keys, `symbol_map.PEPE`, seed `strategy.universe` list, venue/timeframe/equity/dry-run, carry gate parameters, long/short trade caps, all fleet gate fields, and NUI keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

Startup/month turn
  |
  +-- _load_all_history_for_calibration()
  +-- _load_mcap()
  +-- AdaptiveTrendV11HO.calibrate()
  +-- setup_month_plan()
  +-- MonthPlan(symbols, weights, directions)
  +-- _update_subscriptions_for_plan()

6h bar
  |
  +--> on_bar()
        |
        +-- append bar to symbol history
        +-- if calibration due: _calibrate()
        +-- compute exits with AdaptiveTrendV11HO
        +-- _process_exit()
        +-- compute entries with AdaptiveTrendV11HO
        +-- _process_entry()
              |
              +-- confirm current plan membership
              +-- long/short cap check
              +-- carry multiplier / entry weight
              +-- margin and daily/circuit risk checks
              +-- _submit_entry()

ORDER FLOW

_submit_entry()
  |
  +-- _compute_entry_weight()
  +-- _next_hedging_position_id()
  +-- configure/set_symbol_leverage()
  +-- quantize_qty_to_step()
  +-- order_factory.market(BUY or SELL)
  +-- submit_order(position_id)
        |
        +-- on_order_filled:
              +-- record_open()
              +-- submit_hard_floor_stop()
              +-- update OpenPosition/_S6EntryMetadata
              +-- NUI leg overlays/report open
        +-- rejection/cancel/expire:
              +-- cleanup pending and optionally mark halted state

_submit_exit()
  |
  +-- resolve NT position/cache/PG fallback
  +-- order side opposite direction
  +-- cancel_hard_floor_stop()
  +-- submit_order()
  +-- close event updates PnL, metadata, risk peak, PG/NUI
```

## Diagram 1 - Strategy Logic Diagram

```text
+---------------------------+
| START on_start            |
+---------------------------+
             |
             v
+---------------------------+
| Subscribe 6h bars         |
| Load 6h history and mcap  |
| Load funding for carry    |
| Build current month plan  |
+---------------------------+
             |
             v
+---------------------------+
| Monthly calibration       |
| long candidates top15 mcap|
| short candidates bottom15 |
| liquidity median>=5M/6h   |
| age>=6m, short age>=18m   |
+---------------------------+
             |
             v
+---------------------------+
| Grid search per asset     |
| theta in .01,.02,.04,.06,.08|
| alpha in 1.5..3.5         |
| L in 5,10,20,40           |
| ATR14 Wilder, MOM pct L   |
| Sharpe threshold long 1.3 |
| Sharpe threshold short1.7 |
+---------------------------+
             |
             v
+---------------------------+
| BTC regime state          |
| SMA200 6h, ATR rank 168   |
| rank<0.40 stable          |
| A bull stable 1.0/1.0     |
| B bull chaotic .7/.7      |
| C bear stable .5/1.0      |
| D bear chaotic 0/.5       |
+---------------------------+
             |
             v
+---------------------------+
| on_bar 6h                 |
+---------------------------+
             |
             v
+---------------------------+
| Append bar to symbol buf  |
| If BTC month changed      |
| recalibrate and reload    |
| funding carry             |
+---------------------------+
             |
             v
      +----------------+
      | Plan exists?   |
      +----------------+
      |NO        |YES
      v          v
+----------+ +----------------+
| END bar  | | Position open? |
+----------+ +----------------+
             |YES       |NO
             v          v
+------------------------------+ +-------------------------+
| Append bar to position buffer| | Entry gate - paused?    |
| maxlen=ATR14+5               | +-------------------------+
| bars_held += 1               | |YES        |NO
+------------------------------+ v           v
             |                 +------+ +----------------------+
             v                 | END  | | Halted circuit?      |
+------------------------------+ +------+ +----------------------+
| New stop                     |          |YES        |NO
| if len<15 keep old           |          v           v
| ATR14 Wilder from pos buffer |       +------+ +----------------------+
| long=max(old,C-alpha*ATR)    |       | END  | | In month window?     |
| short=min(old,C+alpha*ATR)   |       +------+ +----------------------+
+------------------------------+                |NO        |YES
             |                                  v          v
             v                               +------+ +----------------------+
+------------------------------+             | END  | | Entered this month? |
| Exit condition               |             +------+ +----------------------+
| long: close < stop           |                      |YES        |NO
| short: close > stop          |                      v           v
+------------------------------+                   +------+ +----------------------+
|YES        |NO                                     | END  | | entry_after active? |
v           v                                      +------+ +----------------------+
+---------+ +----------+                                    |YES        |NO
| EXIT    | | END bar  |                                    v           v
| market  | +----------+                                 +------+ +----------------------+
+---------+                                              | END  | | In long/short plan? |
                                                         +------+ +----------------------+
                                                                  |NO        |YES
                                                                  v          v
                                                               +------+ +----------------------+
                                                               | END  | | Regime mult > 0?    |
                                                               +------+ +----------------------+
                                                                        |NO        |YES
                                                                        v          v
                                                                     +------+ +----------------------+
                                                                     | END  | | Position cap ok?    |
                                                                     +------+ +----------------------+
                                                                              |NO        |YES
                                                                              v          v
                                                                           +------+ +----------------------+
                                                                           | END  | | Weight=base*regime  |
                                                                           +------+ | *carry               |
                                                                                    | carry pct .4-.8 and  |
                                                                                    | rising=>1.3, pct>=.8 |
                                                                                    | =>0.7 else 1.0       |
                                                                                    +----------------------+
                                                                                              |
                                                                                              v
                                                                                    +----------------------+
                                                                                    | Momentum signal?     |
                                                                                    | len>=max(L,14)+5     |
                                                                                    | long MOM(L)>theta    |
                                                                                    | short MOM(L)<-theta  |
                                                                                    | stop=C +/- alpha*ATR |
                                                                                    +----------------------+
                                                                                    |NO        |YES
                                                                                    v          v
                                                                                 +------+ +------------------+
                                                                                 | END  | | Market IOC entry |
                                                                                 +------+ +------------------+
```

```text
STRATEGY LOGIC EXTENSION - EXACT CALIBRATION AND TRADE VALUES

+------------------------------+
| Monthly calibration window   |
| cal_end=month_start-24h      |
| cal_start=first day cal_end  |
| warmup=cal_start-60 days     |
+------------------------------+

+------------------------------+
| Universe filters             |
| age >= 6 months              |
| median(close*volume) >=      |
| 5000000 per 6h bar           |
| active vol fraction >= 0.70  |
| when volume > median*0.20    |
| short age >= 18 months       |
| short prior pump <= 0.30     |
| short vol spike <= 10.0      |
| monthly vol <= 0.50          |
| meme prefixes 1000/1000000   |
| excluded from short pool     |
+------------------------------+

+------------------------------+
| Grid search                  |
| theta=.01,.02,.04,.06,.08    |
| alpha=1.5,2.0,2.5,3.0,3.5   |
| L=5,10,20,40                 |
| ATR14 Wilder alpha=1/14      |
| MOM=(P_t-P_t-L)/P_t-L        |
| long entry MOM > theta       |
| short entry MOM < -theta     |
| long stop=P-alpha*ATR        |
| short stop=P+alpha*ATR       |
| fee round trip=2*0.0004      |
+------------------------------+

+------------------------------+
| Plan construction            |
| long Sharpe >= 1.3           |
| short Sharpe >= 1.7          |
| alpha_used=max(alpha,2.5)    |
| keep top 10 longs            |
| keep top 5 shorts            |
| w_long=0.70/n_longs          |
| w_short=0.30/n_shorts        |
+------------------------------+

+------------------------------+
| Regime state                 |
| BTC close > SMA200 6h bars   |
| ATR rank tail=168 bars       |
| stable=rank < 0.40           |
| A bull/stable long=1 short=1 |
| B bull/chaotic long=.7 short=.7|
| C bear/stable long=.5 short=1|
| D bear/chaotic long=0 short=.5|
+------------------------------+

+------------------------------+
| Carry multiplier             |
| funding lookback=250 rows    |
| stale if older than 7 days   |
| pct=rank current in roll     |
| building=current>lag         |
| 0.4 < pct < 0.8 and building |
| => mult=1.3                  |
| pct >= 0.8 => mult=0.7       |
| else mult=1.0                |
+------------------------------+

+------------------------------+
| Entry order                  |
| weight=base*regime*carry     |
| live_equity=get_strategy_eq  |
| trading_pool=equity*(1-0.30) |
| notional=trading_pool*weight |
| qty=notional/entry_price     |
| quantize_qty_to_step         |
| long market IOC BUY          |
| short market IOC SELL        |
+------------------------------+

+------------------------------+
| Exit                         |
| position buffer max=19 bars  |
| new long stop=max(old,       |
| close-alpha*ATR14)           |
| new short stop=min(old,      |
| close+alpha*ATR14)           |
| long exits if close < stop   |
| short exits if close > stop  |
| circuit breaker if dry-run   |
| drawdown <= -25 percent      |
| No take-profit order         |
| No partial strategy exit     |
+------------------------------+
```

## Diagram 2 - Signal And System Flow Diagram

```text
+----------------------+ market data +---------------+ routed bars +-------------------+
| Exchange/data source | ----------> | NT DataEngine | ----------> | Strategy on_bar   |
+----------------------+             +---------------+             +-------------------+
                                                                     |
                                                                     | normalized OHLCV
                                                                     v
+----------------------+ preload/PG  +----------------+ state       +-------------------+
| Historical/PG data   | ---------> | Warmup/loaders | ----------> | Indicator buffers |
+----------------------+            +----------------+             +-------------------+
                                                                     |
                                                                     | entry/exit intent
                                                                     v
+----------------------+ portfolio  +----------------+ order spec  +-------------------+
| Portfolio/cache      | --------> | Risk/position  | ---------> | OrderFactory      |
+----------------------+           | manager        |            +-------------------+
                                   +----------------+                    |
                                                                         | submit order
                                                                         v
+----------------------+ lifecycle +----------------+ API order +-------------------+
| Fill/reject handlers | <------- | ExecutionEngine| -------> | Broker adapter    |
+----------------------+          +----------------+          +-------------------+
          |                              ^                            |
          | metadata/logs                | fills/rejections           | exchange ack/fill
          v                              +----------------------------+
+----------------------+       +-------------------+
| PG/NUI/trade log     |       | Position metadata |
+----------------------+       +-------------------+
```

```text
SIGNAL FLOW EXTENSION - DATA AND ORDER FEEDBACK

+--------------------------+
| Raw data                 |
| Binance futures 6h bars  |
| BTC 6h for regime        |
| mcap DB or approximation |
| PG funding rates         |
+--------------------------+
           |
           v
+--------------------------+
| Transformation           |
| append per-symbol bar    |
| month boundary on BTC    |
| recalibrates plan        |
| plan values feed 6h      |
| entry bars directly      |
+--------------------------+
           |
           v
+--------------------------+
| Entry order              |
| market IOC BUY or SELL   |
| HEDGING PositionId       |
| pending entry stores     |
| initial stop and pid     |
+--------------------------+
           |
           v
+--------------------------+
| Fill feedback            |
| attaches _S6 metadata    |
| records open PG/NUI      |
| hard floor disabled      |
| hard_floor_pct=0.0       |
+--------------------------+
           |
           v
+--------------------------+
| Exit order               |
| market IOC opposite side |
| reduce_only=True live    |
| cancel hard floor on fill|
+--------------------------+
           |
           v
+--------------------------+
| Restart/reconnect        |
| on_load metadata         |
| risk peak/halted optional|
| recovery guard blocks    |
| entries before startup   |
+--------------------------+
```

## Data Boundary

- Current supported cadence: 6h strategy bars plus calibration history and futures mark prices.
- Runtime sources: Binance futures live bars/mark prices, historical data loader for calibration, market-cap loader, Redis MessageBus, PG/NUI state.
- Consumer required cadence: 6h strategy loop plus 3 minute NUI heartbeat.
- Known boundary gaps from evidence: no live calibration-history timestamp or market-cap freshness audit was run.

## Phase 3 Strategy-Accounting Hook — 2026-10-29

At source commit `7de4d936`, `_submit_entry` preserves S6 calibration, leverage, readiness, and weighted-sizing checks, then runs the shared frozen-allocation comparison and records a shadow `ENTRY_INTENT` before order construction and submit. `STRATEGY_ACCOUNTING_MODE` defaults to `off`; shadow failures are diagnostic, do not block, and do not change S6's existing signal/regime weight or submitted quantity. Exits/reductions and the existing margin gate are unchanged. The shared bridge emits exact fill/fee identities and only complete isolated signed-leg funding evidence; ambiguity remains HOUSE/unattributed. The runner was not recreated at the deployment checkpoint, so no active/soaked display or enforcement is claimed.
