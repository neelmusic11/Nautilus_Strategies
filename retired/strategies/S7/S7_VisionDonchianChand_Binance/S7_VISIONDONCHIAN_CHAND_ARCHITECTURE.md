# S7 VisionDonchianChand Architecture

Evidence date: 2026-06-06.

This document covers live NT-v3 service `s7-visiondonchand` / container `nt-v3-s7-visiondonchand`, strategy id `s7_visiondonchand_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/s7-visiondonchand.yml`
- Strategy config: `strategy_config.yaml`
- Strategy code: `VisionDonchianChand_NT.py`
- Imported shared modules: `log_truth`, `order_sizing`, `futures_risk`, `position_id`, `risk_state`, `trade_logging`, `boot_checks`, `daily_pnl_kill_mixin`, `order_lifecycle_mixin`, `position_metadata_mixin`, `sl_gate_mixin`
- Docker state observed 2026-06-06: `nt-v3-s7-visiondonchand` was `Up 4 days (healthy)`

## Runtime Topology

```text
nt-v3-s7-visiondonchand
  |
  +-- /shared/master_data.sqlite -> /mnt/data/master_data.sqlite
  +-- run.py --demo --config S7/.../strategy_config.yaml
        |
        +-- Binance futures HEDGING clients
        +-- Redis MessageBus
        +-- NUIBridgeActor
        +-- VisionDonchianV1_2_Chand_NTStrategy
```

## Config Contract

The YAML resolves `strategy_path` to `VisionDonchianChand_NT:VisionDonchianV1_2_Chand_NTStrategy`, `config_path` to `VisionDonchianChand_NT:VisionDonchianV1_2_Chand_NTConfig`, and account to `futures`.

The strategy is a bidirectional 1h Donchian breakout with a Chandelier stop variant. Longs are intended for bull regimes A/B, shorts for bear regimes C/D. It uses `donchian_n: 1200`, `atr_len: 72`, `atr_mult: 3.5`, short equivalents, `chandelier_lookback_bars: 22`, `chandelier_atr_mult: 3.0`, `max_open_trades: 10`, `max_short_trades: 5`, bear persistence, G1/G9/REG-V11/G7 gates enabled, `$2M/day` liquidity threshold, hard floor, daily kill, and position id prefix `S7-VDC-`.

## Strategy Components

```text
VisionDonchianV1_2_Chand_NTConfig
OpenPosition
FundingState
PendingEntryContext
VisionDonchianV1_2_Chand_NTStrategy
  -> DailyPnLKillMixin
  -> OrderLifecycleMixin
  -> PositionMetadataMixin
  -> SLGateMixin
  -> Strategy
```

Main moving methods include `on_start`, `on_bar`, `_compute_donchian_full`, `_update_wilder_atr`, `_update_btc_regime`, `_compute_regime`, `_warmup_bear_persistence`, `_load_funding_rates`, `_is_funding_crowded_long`, `_is_funding_crowded_short`, `_passes_volume_gate`, `_passes_short_volume_gate`, `_flush_signal_queue`, `_enter_long`, `_enter_short`, `_check_short_exit`, `_exit_position`, `_load_historical_data`, `_load_historical_data_sqlite`, and recovery/NUI methods.

## Signal Flow

```text
1h bar
  |
  +--> historical/live OHLCV buffers
  +--> ATR and Donchian high/low
  +--> BTC regime A/B/C/D
  +--> bear persistence
  +--> SLGateMixin:
  |     G1 enabled, G9 enabled, REG-V11 enabled, G7 volume sort enabled
  |
  +-- bull regime A/B:
  |      long Donchian breakout -> _enter_long
  |
  +-- bear regime C/D:
         short Donchian breakdown -> _enter_short
```

The distinguishing S7 exit component is the Chandelier stop for shorts, implemented by `_check_short_exit`, using rolling-low anchor plus ATR cushion from the config.

## Orders, Stops, And Risk

- Entries submit market orders under HEDGING OMS with generated position IDs.
- Quantity is floored through `quantize_qty_to_step`.
- Futures leverage is selected by regime through `_leverage_for_regime` and applied via `_apply_regime_leverage_all`.
- Funding crowding checks are implemented for both long and short sides.
- Order rejection/cancel/expire callbacks clean pending entry state.
- `on_save`/`on_load` persist custom state and metadata.
- Docker health checks `/tmp/vdc_chand_1h_health` under 7200 seconds.

## Complete Module Inventory

Runtime/container modules: `strategies.d/s7-visiondonchand.yml`, container `nt-v3-s7-visiondonchand`, `run.py`, Binance futures clients, Redis MessageBus, NUIBridgeActor, SDK mount, sidecar/ops mount, SQLite cold-start mount, PG/Binance/Telegram secrets, health file `/tmp/vdc_chand_1h_health`.

Static source imports in `VisionDonchianChand_NT.py`:

```text
stdlib: time, pathlib.Path, dataclasses.field/dataclass, json, logging, math, os,
        sys, collections.deque, datetime.datetime/timezone, typing.Optional
third-party: numpy, pandas
Nautilus: StrategyConfig, unix_nanos_to_dt, TimeEvent, Bar, BarSpecification,
          BarType, MarkPriceUpdate, BarAggregation, OrderSide, PositionSide,
          PriceType, TimeInForce, OrderCanceled, OrderDenied, OrderExpired,
          OrderFilled, OrderRejected, UUID4, ClientOrderId, InstrumentId,
          PositionId, Price, Strategy
shared: admit_cache_position, fetch_log_truth_keys, quantize_qty_to_step,
        FuturesRiskError, configure, get_strategy_equity, set_symbol_leverage,
        build_hedging_position_id, load_peak, save_peak, record_open,
        assert_bnb_burn_disabled, DailyPnLKillMixin, OrderLifecycleMixin,
        PositionMetadataMixin, SLGateMixin
```

Config-key inventory: runner fields, all NT HEDGING/adapter/exec/risk/portfolio/data/message-bus keys, all long/short Donchian, chandelier, leverage, bear-persistence, gate, hard-floor, runtime and NUI keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

1h futures bar
  |
  +--> on_bar()
        |
        +-- symbol and instrument resolution
        +-- append OHLCV buffers
        +-- _update_wilder_atr()
        +-- if BTC: _update_btc_regime(), _compute_regime()
        +-- _warmup_bear_persistence()
        +-- if position open:
        |     +-- long ATR stop/trailing path
        |     +-- _check_short_exit()
        |           +-- chandelier rolling-low anchor
        |           +-- ATR * chandelier_atr_mult cushion
        |     +-- _exit_position()
        |
        +-- if flat:
              +-- _compute_donchian_full()
              +-- G1/G9/REG-V11/G7 gates through SLGateMixin
              +-- long bull breakout -> _enter_long()
              +-- short bear breakdown -> _enter_short()

ORDER FLOW

_enter_long/_enter_short
  |
  +-- regime leverage selection
  +-- futures_risk set leverage
  +-- quantize_qty_to_step()
  +-- build_hedging_position_id(prefix=S7-VDC-)
  +-- market BUY/SELL
  +-- submit_order(position_id)
        |
        +-- fill: metadata + record_open + hard-floor/report open
        +-- reject/deny/cancel/expire: pending cleanup

_exit_position
  |
  +-- resolve side and qty
  +-- BUY for short exit / SELL for long exit
  +-- submit market exit
  +-- on_position_closed reports PnL and detaches state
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
      |        | SELL    | | Chandelier stop?      | | C <= trail?       | | Short entry eval |
      |        | maxhold | | low22 + ATR*3.0       | +-------------------+ +------------------+
      |        +---------+ +-----------------------+ |YES       |NO                  |
      |                    |YES        |NO           v          v                   v
      |                    v           v       +---------+ +------------------+ +----------------------+
      |               +----------+ +-------------------+ | SELL    | | C < dc_low?        |
      |               | SELL     | | ATR missing and    | | long ATR| +----------------------+
      |               | chand    | | C>=trough*(1+stop)?| +---------+ |NO        |YES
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
STRATEGY LOGIC EXTENSION - EXACT VALUES

+------------------------------+
| Shared closed 1h inputs      |
| long Donchian N=1200 closes  |
| short Donchian N=1200 closes |
| dc_mid=(dc_high+dc_low)/2    |
| ATR72 Wilder alpha=1/72      |
| TR=max(H-L,abs(H-prevC),     |
|        abs(L-prevC))         |
+------------------------------+

+------------------------------+
| BTC regime                   |
| BTC SMA4800 prior closes     |
| bull=close>SMA4800           |
| ATR rank uses ATR168 hist8760|
| stable=rank < 0.40           |
| A long lev=3.0               |
| B long lev=1.5               |
| C short lev=1.5              |
| D short lev=3.0              |
| bear persist needed=14 days  |
+------------------------------+

+------------------------------+
| Long entry all AND           |
| BTC bull                     |
| flat symbol                  |
| close > dc_high              |
| G9 rolling daily >=1000000   |
| long funding gate passes     |
| daily kill threshold=0.08    |
| SLGate passes                |
| long_count < 10              |
+------------------------------+

+------------------------------+
| Short entry all AND          |
| BTC bear                     |
| close < dc_low               |
| shorts_unlocked true         |
| sym != BTC                   |
| pair EMA4800 warmup >=2400   |
| close < pair EMA4800         |
| short daily notional>=2000000|
| short funding gate passes    |
| short_count < 5              |
+------------------------------+

+------------------------------+
| Long exits                   |
| 1 close <= peak*(1-stop)     |
| stop=min(3.5*ATR72/C,0.20)   |
| 2 close < dc_mid             |
| 3 BTC bear force exit        |
| market SELL reduce_only      |
+------------------------------+

+------------------------------+
| Short exits priority         |
| stale pending clear >5 bars  |
| 1 BTC bull force exit        |
| 2 max hold if enabled        |
| default gate=false value=168h|
| 3 Chandelier stop            |
| rolling_low over 22 lows     |
| chand=rolling_low+ATR72*3.0  |
| exit if close >= chand       |
| 4 warmup fallback            |
| close>=trough*(1+stop_frac)  |
| 5 close > dc_mid             |
| market BUY reduce_only       |
+------------------------------+

+------------------------------+
| Position sizing              |
| deploy=equity*(1-0.20)       |
| long slot=deploy/10          |
| short slot=deploy/5          |
| notional=slot*side leverage  |
| qty=notional/close           |
| quantize_qty_to_step         |
| No take-profit order         |
| No partial exit logic        |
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
SIGNAL FLOW EXTENSION - ORDER AND FEEDBACK

+--------------------------+
| Raw data                 |
| Binance futures 1h bars  |
| mark prices for uPnL     |
| PG funding and candles   |
+--------------------------+
           |
           v
+--------------------------+
| Transformation           |
| symbol map 1000* bases   |
| append OHLCV buffers     |
| update Donchian/ATR      |
| update pair EMA4800      |
| update BTC regime        |
+--------------------------+
           |
           v
+--------------------------+
| Entry order              |
| long market IOC BUY      |
| short market IOC SELL    |
| HEDGING PositionId       |
| pending context by coid  |
+--------------------------+
           |
           v
+--------------------------+
| Exit protection          |
| hard-floor stop managed  |
| by shared fill handlers  |
| software exits submit    |
| reduce-only market close |
+--------------------------+
           |
           v
+--------------------------+
| Feedback loop            |
| fill creates OpenPosition|
| open symbol gates entry  |
| exit fill clears state   |
| rejected/canceled orders |
| clean pending contexts   |
+--------------------------+
           |
           v
+--------------------------+
| Restart/reconnect        |
| persisted aux state      |
| NT cache positions_open  |
| recovery guard blocks    |
| duplicate entries        |
+--------------------------+
```

## Data Boundary

- Current supported cadence: 1h decisions with futures mark-price updates.
- Runtime sources: Binance futures live bars, SQLite/PG historical data loaders, Redis MessageBus, PG/NUI state.
- Consumer required cadence: 1h strategy loop plus 3 minute NUI heartbeat.
- Known boundary gaps from evidence: no DB timestamp/freshness query was run.
