# S1 VD V1.2 Bidir Architecture

Evidence date: 2026-06-06.

This document covers the live NT-v3 service `s1-vd-v12-bidir` / container `nt-v3-s1-vd-v12-bidir`, strategy id `s1_vd_v12_bidir_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/s1-vd-v12-bidir.yml`
- Strategy config: `s1_vd_v12_config.yaml`
- Strategy code: `VisionDonchianV1_2_NT.py`
- Shared modules imported by code: `log_truth`, `daily_pnl_kill_mixin`, `order_lifecycle_mixin`, `sl_gate_mixin`, `order_sizing`, `position_metadata_mixin`, `futures_risk`, `position_id`, `risk_state`, `symbol_normalization`, `trade_logging`
- Runner: `/home/neelesh/Nautilus_Strategies/strategies/run.py`
- Docker state observed 2026-06-06: `nt-v3-s1-vd-v12-bidir` was `Up 4 days (healthy)`

## Runtime Topology

```text
nt-v3-s1-vd-v12-bidir
  |
  +-- run.py --demo --config S1/.../s1_vd_v12_config.yaml
        |
        +-- Binance USDT-M futures data/exec clients, HEDGING OMS
        +-- Redis MessageBus -> nt-v3-cdc-translator
        +-- NUIBridgeActor -> PG/NUI operational tables
        +-- VisionDonchianV1_2_NTStrategy
```

## Config Contract

The config resolves `strategy_path` to `VisionDonchianV1_2_NT:VisionDonchianV1_2_NTStrategy`, `config_path` to `VisionDonchianV1_2_NT:VisionDonchianV1_2_NTConfig`, and `account` to `futures`.

The NT block matches the S1 futures safety envelope: HEDGING OMS, native stop and native trailing-stop capability, external order claims, stop flattening, reconciliation, filtered foreign/manual reports, mark-price uPnL, sequence validation, Redis MessageBus, and NT save/load state.

The strategy block is bidirectional on 1h bars. Bull regimes A/B enable the long Donchian breakout inherited from V1C. Bear regimes C/D enable the short reverse-Donchian breakdown. Capacity is split across `max_open_trades: 10` for longs and `max_short_trades: 5` for shorts. Short-specific controls include `short_donchian_n`, `short_atr_mult`, `short_stoploss`, pair SMA gate, BTC momentum gate, optional short max-hold gate, short funding crowding thresholds, stricter short daily-notional threshold, short leverage for regimes C/D, and `bear_persist_days: 14`.

## Strategy Components

```text
VisionDonchianV1_2_NTConfig
OpenPosition
FundingState
PendingEntryContext
_V12EntryMetadata
VisionDonchianV1_2_NTStrategy
  -> DailyPnLKillMixin
  -> OrderLifecycleMixin
  -> PositionMetadataMixin
  -> SLGateMixin
  -> Strategy
```

The main strategy methods include `on_start`, `on_bar`, `_compute_donchian_full`, `_update_wilder_atr`, `_update_btc_regime`, `_compute_regime`, `_warmup_bear_persistence`, `_load_funding_rates`, `_is_funding_crowded_long`, `_is_funding_crowded_short`, `_passes_volume_gate`, `_passes_short_volume_gate`, `_flush_signal_queue`, `_enter_long`, `_enter_short`, `_exit_position`, `on_save`, `on_load`, `_init_nui`, `_init_pg`, and force-exit handling.

## Signal Architecture

```text
1h bar stream
  |
  +--> per-symbol OHLCV buffers
  +--> BTC 200d SMA and ATR-volatility regime
  +--> bear-persistence tracker
  +--> long Donchian channel high/low
  +--> short reverse-Donchian channel high/low
  +--> funding and volume gates
  |
  +-- if regime A/B:
  |      long candidate -> long funding gate -> volume/history/capacity -> BUY
  |
  +-- if regime C/D and bear_persist_days satisfied:
         short candidate -> short funding gate -> short liquidity/pair trend/BTC momentum -> SELL short
```

Long entry is the same Donchian breakout design as V1C: breakout over the prior `donchian_n` channel with ATR stop sizing. Short entry is the reverse channel breakdown: close below the prior `short_donchian_n` minimum, gated by bear regime persistence and short-specific crowding/liquidity filters.

## Orders, Stops, And Exits

- Long entries call `_enter_long`; short entries call `_enter_short`.
- Quantities are floored through `quantize_qty_to_step`.
- Position IDs use `build_hedging_position_id` so long and short legs are distinct under HEDGING OMS.
- Entry metadata stores side, price, size, stop, and signal context for recovery.
- Exits route through `_exit_position` and order lifecycle callbacks.
- Short positions have optional max-hold logic and short stop fractions from config.
- Mark-price updates feed uPnL and operational reporting through `on_mark_price`.

## Operational Controls

- Daily PnL kill blocks new entries after configured loss threshold.
- `futures_risk` handles leverage and strategy equity.
- `on_save`/`on_load` preserve strategy state; `_reconcile_loaded_auxiliary_state` rebuilds auxiliary tracking after restart.
- NUI heartbeat file: compose checks `/tmp/s1_vd_v12_bidir_health` under 7200 seconds.
- Redis MessageBus uses `streams_prefix: nautilus_msgbus`, msgpack encoding, and 60 minute autotrim.

## Complete Module Inventory

Runtime/container modules are the same NT-v3 chain used by S1 classic but with service-specific names: `strategies.d/s1-vd-v12-bidir.yml`, container `nt-v3-s1-vd-v12-bidir`, log mount `./logs/s1-vd-v12`, sidecar mTLS mounts, PG/Redis/NUI env, Binance/PG/Telegram secrets, and health file `/tmp/s1_vd_v12_bidir_health`.

`run.py` modules used for this strategy: sidecar health probe, sidecar provider class installer, YAML loading, importlib strategy/config loading, NT contract validation, external order claims, Binance futures data/exec client factories, TradingNodeConfig construction, NUIBridgeActor construction, Redis MessageBus config, DBV3 startup gates, secret discipline, NUI runtime metadata publication, TradingNode lifecycle.

Static source imports in `VisionDonchianV1_2_NT.py`:

```text
stdlib: time, pathlib.Path, dataclasses.field/dataclass, json, logging, math, os,
        sys, collections.deque, datetime.datetime/timezone, typing.Optional
third-party: numpy, pandas
Nautilus: StrategyConfig, unix_nanos_to_dt, TimeEvent, Bar, BarSpecification,
          BarType, MarkPriceUpdate, BarAggregation, OrderSide, PositionSide,
          PriceType, TimeInForce, OrderCanceled, OrderDenied, OrderExpired,
          OrderFilled, OrderRejected, UUID4, ClientOrderId, InstrumentId,
          PositionId, Price, Strategy
shared: admit_cache_position, fetch_log_truth_keys, DailyPnLKillMixin,
        OrderLifecycleMixin, SLGateMixin, quantize_qty_to_step,
        PositionMetadataMixin, FuturesRiskError, configure, get_strategy_equity,
        set_symbol_leverage, build_hedging_position_id, load_peak, save_peak,
        to_futures_ticker, from_futures_ticker, record_open
```

Config-key inventory from `s1_vd_v12_config.yaml`: `strategy_path`, `config_path`, `account`, the same NT HEDGING/reconciliation/portfolio/data/message-bus/save-state keys as S1 classic, long Donchian keys, short Donchian keys, short pair SMA gate, BTC momentum gate, short max-hold gate, long/short funding keys, long/short capacity keys, history/liquidity keys, long/short leverage keys, bear persistence, regime ATR keys, fleet gate keys, and all NUI keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

Binance 1h futures bar
  |
  +--> on_bar()
        |
        +-- update per-symbol buffers and ATR
        +-- if BTC: update BTC SMA/ATR regime and bear persistence
        +-- if open:
        |     +-- long stop/trailing check
        |     +-- short stop/max-hold/trailing check
        |     +-- _exit_position(reason)
        |
        +-- if flat and regime A/B:
        |     +-- _compute_donchian_full()
        |     +-- long breakout check
        |     +-- _is_funding_crowded_long()
        |     +-- _passes_volume_gate()
        |     +-- capacity max_open_trades
        |     +-- _enter_long()
        |
        +-- if flat and regime C/D:
              +-- bear_persist_days satisfied?
              +-- reverse Donchian breakdown
              +-- short_pair_sma_gate
              +-- btc_momentum_gate
              +-- _is_funding_crowded_short()
              +-- _passes_short_volume_gate()
              +-- capacity max_short_trades
              +-- _enter_short()

ORDER FLOW

_enter_long() / _enter_short()
  |
  +-- select leverage: long A/B or short C/D
  +-- compute slot notional from equity, leverage_buffer, capacity
  +-- quantize_qty_to_step()
  +-- build_hedging_position_id(symbol, side, sequence)
  +-- order_factory.market(BUY for long, SELL for short)
  +-- register PendingEntryContext + _V12EntryMetadata
  +-- submit_order(order, position_id)
        |
        +-- fill: record_open, attach metadata, track OpenPosition
        +-- reject/deny/cancel/expire: cleanup pending order kind

_exit_position()
  |
  +-- resolve side from OpenPosition/metadata/NT cache
  +-- BUY exits shorts, SELL exits longs
  +-- submit market exit with hedging position id
  +-- on_position_closed computes/report PnL and releases metadata
```

## Diagram 1 - Strategy Logic Diagram

```text
+---------------------------+
| START on_start            |
+---------------------------+
             |
             v
+---------------------------+
| Subscribe 1h pair bars    |
| Load history/funding      |
| Compute BTC regime        |
+---------------------------+
             |
             v
+---------------------------+
| on_bar 1h                 |
+---------------------------+
             |
             v
+---------------------------+
| Compute Donchian before   |
| append: high=max last1200 |
| low=min last1200          |
| mid=(high+low)/2          |
+---------------------------+
             |
             v
+---------------------------+
| Append OHLCV, update ATR72|
| Wilder alpha=1/72         |
| Pair EMA4800 for shorts   |
+---------------------------+
             |
             v
      +----------------+
      | BTC bar?       |
      +----------------+
      |YES        |NO
      v           v
+------------------------+ +--------------------+
| BTC SMA4800 and        | | Continue symbol    |
| regime A/B/C/D         | +--------------------+
| bear days >=14 unlock  |
+------------------------+
      |        |
      +--------+
             |
             v
+-----------------------------+
| Short position open?        |
+-----------------------------+
|YES                 |NO
v                    v
+-----------------------------+      +----------------------+
| Short exit ladder           |      | BTC bull?            |
+-----------------------------+      +----------------------+
       |                             |YES        |NO
       v                             v           v
+-----------------------------+ +---------------------+ +----------------------+
| exit_pending stale >5 bars? | | Long side branch    | | Bear short branch    |
+-----------------------------+ +---------------------+ +----------------------+
|YES        |NO                        |                       |
v           v                         v                       v
+---------+ +---------------------+ +---------------------+ +----------------------+
| clear   | | BTC bull?           | | Long position open? | | Long open?           |
| pending | +---------------------+ +---------------------+ +----------------------+
+---------+ |YES        |NO        |YES        |NO          |YES        |NO
      |     v           v         v           v            v           v
      | +---------+ +--------------------+ +-----------------------+ +---------------------+
      | | SELL    | | max hold enabled   | | peak=max(peak,C)      | | Exit long reason    |
      | | regime  | | and held>=168h?    | | trail=peak*(1-stop)  | | g1_bear_force_exit |
      | +---------+ +--------------------+ +-----------------------+ +---------------------+
      |             |YES        |NO        |         |                         |
      |             v           v         v         v                         v
      |        +---------+ +-----------------------+ +-------------------+ +------------------+
      |        | SELL    | | ATR trough stop?      | | C <= trail?       | | Short entry eval |
      |        | maxhold | | trough*(1+stop_frac)  | +-------------------+ +------------------+
      |        +---------+ +-----------------------+ |YES       |NO                  |
      |                    |YES        |NO           v          v                   v
      |                    v           v       +---------+ +------------------+ +----------------------+
      |               +----------+ +-------------------+ | SELL    | | C < dc_low?        |
      |               | SELL     | | ATR missing and    | | long ATR| +----------------------+
      |               | shortATR | | C>=trough*(1+stop)?| +---------+ |NO        |YES
      |               +----------+ +-------------------+            v          v
      |                            |YES       |NO             +----------------+ +----------------------+
      |                            v          v              | C < dc_mid?     | | shorts_unlocked?     |
      |                       +---------+ +----------------+ +----------------+ +----------------------+
      |                       | SELL    | | C > dc_mid?    | |YES       |NO     |NO        |YES
      |                       | warmup  | +----------------+ v          v      v          v
      |                       +---------+ |YES       |NO   +---------+ +-----+ +------+ +----------------------+
      |                                   v          v    | SELL    | |hold | | END  | | F1 close<pairEMA?   |
      |                              +---------+ +------+ | dc_mid  | +-----+ +------+ +----------------------+
      |                              | SELL    | | hold | +---------+                         |NO       |YES
      |                              | dc_mid  | +------+                                   v         v
      |                              +---------+                                      +------+ +----------------------+
      |                                                                                | END  | | BTC momentum gate?  |
      |                                                                                +------+ +----------------------+
      |                                                                                         |BLOCK     |PASS
      |                                                                                         v          v
      |                                                                                      +------+ +----------------------+
      |                                                                                      | END  | | sym != BTC?         |
      |                                                                                      +------+ +----------------------+
      |                                                                                               |NO      |YES
      |                                                                                               v        v
      |                                                                                            +------+ +----------------------+
      |                                                                                            | END  | | G9 short notional   |
      |                                                                                            +------+ | >=2000000?          |
      |                                                                                                   +----------------------+
      |                                                                                                   |NO        |YES
      |                                                                                                   v          v
      |                                                                                                +------+ +----------------------+
      |                                                                                                | END  | | short funding ok?   |
      |                                                                                                +------+ +----------------------+
      |                                                                                                         |NO        |YES
      |                                                                                                         v          v
      |                                                                                                      +------+ +----------------------+
      |                                                                                                      | END  | | cap<5 and gates ok? |
      |                                                                                                      +------+ +----------------------+
      |                                                                                                               |NO       |YES
      |                                                                                                               v         v
      |                                                                                                            +------+ +------------------+
      |                                                                                                            | END  | | SELL market IOC  |
      |                                                                                                            +------+ +------------------+
```

```text
STRATEGY LOGIC EXTENSION - EXACT LONG AND SHORT VALUES

+------------------------------+
| Shared closed 1h bar inputs  |
| Donchian long N=1200 closes  |
| Donchian short N=1200 closes |
| ATR72 Wilder alpha=1/72      |
| TR=max(H-L,abs(H-prevC),     |
|        abs(L-prevC))         |
+------------------------------+
              |
              v
+------------------------------+
| Regime and leverage          |
| BTC SMA4800 prior closes     |
| bull=BTC close > SMA4800     |
| regime ATR168 rank hist8760  |
| stable=rank < 0.40           |
| A long lev=3.0               |
| B long lev=1.5               |
| C short lev=1.5              |
| D short lev=3.0              |
| max_leverage=3.0             |
+------------------------------+

+------------------------------+
| Long entry all AND           |
| BTC bull true                |
| flat symbol                  |
| close > dc_high              |
| G9 rolling daily >=1000000   |
| long funding not crowded     |
| daily kill not blocking      |
| SLGate not blocking          |
| long_count < 10              |
+------------------------------+

+------------------------------+
| Long exits priority          |
| 1 close <= peak*(1-stop)     |
| stop=min(3.5*ATR72/C,0.20)   |
| 2 close < dc_mid             |
| 3 BTC bear force exit        |
| all exits market SELL        |
+------------------------------+

+------------------------------+
| Short entry all AND          |
| BTC bull false               |
| bear_day_count >= 14         |
| close < dc_low               |
| sym != BTC                   |
| short_pair_sma_gate true:    |
| EMA4800 warmup >=2400 bars   |
| close < pair EMA4800         |
| G9 daily >=2000000           |
| short funding not crowded    |
| daily kill not blocking      |
| SLGate not blocking          |
| short_count < 5              |
+------------------------------+

+------------------------------+
| Short exits priority         |
| 1 BTC bull force exit        |
| 2 max hold if gate enabled   |
| short_max_hold_gate=false    |
| value when enabled=168 hours |
| 3 close >= trough*(1+stop)   |
| stop=min(3.5*ATR72/C,0.20)   |
| 4 close > dc_mid             |
| all exits market BUY         |
+------------------------------+

+------------------------------+
| Funding gates                |
| Long block current > p99     |
| or persist>=6 and current>p95|
| p99=99th percentile          |
| p95=95th percentile          |
| Short block current < p1     |
| or abs(persist)>=6 and       |
| current < p5                 |
| p1=1st percentile            |
| p5=5th percentile            |
+------------------------------+

+------------------------------+
| Position sizing              |
| deploy=equity*(1-0.20)       |
| long slot=deploy/10          |
| short slot=deploy/5          |
| notional=slot*side_leverage  |
| qty=notional/close           |
| quantize_qty_to_step         |
| No take-profit order         |
| No partial exit logic        |
| Gap through stop exits on    |
| next closed 1h bar by market |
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
SIGNAL FLOW EXTENSION - ORDER AND RESTART FEEDBACK

+--------------------------+
| Data transformations     |
| raw Binance 1h LAST bars |
| no resampling in strategy|
| futures 1000* map        |
| warmup fills same buffers|
+--------------------------+
           |
           v
+--------------------------+
| Entry order              |
| long: market IOC BUY     |
| short: market IOC SELL   |
| HEDGING PositionId ends  |
| LONG or SHORT            |
+--------------------------+
           |
           v
+--------------------------+
| Fill feedback            |
| pending entry context    |
| creates OpenPosition     |
| records PG/NUI open      |
| submits hard-floor stop  |
+--------------------------+
           |
           v
+--------------------------+
| Partial fills            |
| lifecycle handler updates|
| cumulative position      |
| hard-floor coverage is   |
| managed by shared handler|
+--------------------------+
           |
           v
+--------------------------+
| Exit order cleanup       |
| cancel hard-floor stop   |
| submit reduce-only close |
| fill logs PnL and removes|
| metadata/open state      |
+--------------------------+
           |
           v
+--------------------------+
| Restart/reconnect        |
| on_load restores state   |
| NT cache positions_open  |
| gates duplicate entries  |
| recovery guard blocks    |
| entry before startup done|
+--------------------------+
```

## Data Boundary

- Current supported cadence: 1h decision cadence with futures mark-price updates.
- Runtime sources: Binance live bars/mark prices, strategy historical data/funding data loaders, PG/NUI state, Redis MessageBus.
- Consumer required cadence: 1h strategy loop plus 1 minute NUI heartbeat.
- Known boundary gaps from evidence: no max DB timestamp or live log freshness audit was performed here; Docker health only confirms current container status.
