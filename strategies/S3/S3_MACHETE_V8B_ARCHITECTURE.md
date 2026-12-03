# S3 Machete V8b Architecture

Evidence date: 2026-06-06.

This document covers live NT-v3 service `s3-machete-v8b` / container `nt-v3-s3-machete-v8b`, strategy id `s3_machete_v8b_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/s3-machete-v8b.yml`
- Strategy config: `strategy_config.yaml`
- Strategy code: `MacheteV8b_NT.py`
- Imported shared modules: `boot_checks`, `daily_pnl_kill_mixin`, `futures_risk`, `nui_pg_wiring`, `order_lifecycle_mixin`, `position_metadata_mixin`, `sl_gate_mixin`
- Docker state observed 2026-06-06: `nt-v3-s3-machete-v8b` was `Up 3 days (unhealthy)`

## Runtime Topology

```text
nt-v3-s3-machete-v8b
  |
  +-- /shared/master_data.sqlite -> /mnt/data/master_data.sqlite
  +-- run.py --demo --config S3/.../strategy_config.yaml
        |
        +-- Binance futures data/exec clients
        +-- Redis MessageBus
        +-- NUIBridgeActor
        +-- MacheteV8b_NT
```

## Config Contract

`strategy_path` is `MacheteV8b_NT:MacheteV8b_NT`; `config_path` is `MacheteV8b_NT:MacheteV8bConfig`; account is `futures`.

The strategy is a long-only multi-signal 15m system with 1h informative filter/exit. Configured runtime includes dynamic universe, SQLite cold start path, `initial_equity: 400.0`, `max_open_trades: 10`, `startup_bars_15m: 500`, `stoploss: 0.10`, G1 disabled universally, G9 enabled at `$5M/day`, REG-V11 disabled pending BTC 365d 1h backfill and seeding validation, G7 volume sorting enabled, daily kill, hard floor, and position id prefix `S3-MACHETE-`. No S3/MacheteV8b short-side backtest or development-history approval exists in this repo; short-side validation references belong to other strategies. Live capacity must therefore preserve the long-only 10-slot design: PG-recovered rows, NT cache positions, in-memory positions, and pending exits all count until a close is confirmed.

## Strategy Components

```text
MacheteV8bConfig
_EntryMeta
_S15          # 15m per-symbol state
_S1h          # 1h informative per-symbol state
MacheteV8b_NT
  -> DailyPnLKillMixin
  -> OrderLifecycleMixin
  -> PositionMetadataMixin
  -> SLGateMixin
  -> Strategy
```

Main moving methods: `on_start`, `on_bar`, `_process_1h`, `_process_15m`, `_entry_filter_1h`, `_exit_signal_1h`, `_open_position`, `_close_position`, `_g1_ok`, `_g9_ok_15m`, `_flush_signal_queue`, `_rc1_ok`, `_preload_from_db`, `_apply_1h_bar`, `_apply_15m_bar`, and order callbacks.

## Signal Flow

```text
incoming bar
  |
  +-- 1h bar -> _process_1h
  |             + 1h indicators
  |             + entry filter
  |             + exit signal
  |
  +-- 15m bar -> _process_15m
                + ADX / MACD / SSL / Ichimoku style indicators
                + sub-signal functions:
                    _sig_quickie
                    _sig_scalp
                    _sig_adx_smas
                    _sig_awesome_macd
                    _sig_gettin_moist
                    _sig_hlhb
                + 1h informative filter
                + SL gates
                + capacity and signal queue
                + market BUY
```

The config describes the strategy as ADX/MACD/SSL/Ichimoku on 15m bars with 1h informative filtering. The code contains explicit sub-signal functions for each named condition family, plus a separate 1h exit signal.

## Exit And Risk Flow

- 1h exit signal can close a position independent of 15m entries.
- Strategy stoploss is 10%; shared hard floor is configured at 12%.
- Daily PnL kill blocks new entries at the configured drawdown.
- Order sizing and equity use NT cache plus `get_strategy_equity`.
- BNB fee discount preflight is enforced because `allow_bnb_discount` is false.
- Docker health checks `/tmp/machete_15m_health` under 1800 seconds; observed status was unhealthy, so runtime health requires follow-up outside this doc.

## Complete Module Inventory

Runtime/container modules: `strategies.d/s3-machete-v8b.yml`, container `nt-v3-s3-machete-v8b`, `run.py`, Binance futures data/exec clients, HEDGING OMS, Redis MessageBus, NUIBridgeActor, SDK mount, ops/sidecar mount, PG/Binance/Telegram secrets, SQLite cold-start mount, health file `/tmp/machete_15m_health`.

Static source imports in `MacheteV8b_NT.py`:

```text
stdlib: logging, math, sqlite3, time, collections.deque, dataclasses.dataclass/field,
        pathlib.Path, typing.Optional
Nautilus: StrategyConfig, unix_nanos_to_dt, Bar, BarSpecification, BarType,
          MarkPriceUpdate, BarAggregation, OrderSide, PriceType, TimeInForce,
          InstrumentId, Strategy
shared: assert_bnb_burn_disabled, DailyPnLKillMixin, get_strategy_equity,
        init_nui_and_pg, register_force_exit_callback, OrderLifecycleMixin,
        PositionMetadataMixin, SLGateMixin
```

Config-key inventory: `strategy_path`, `config_path`, `account`, all NT OMS/adapter/exec/risk/portfolio/data/message-bus keys, `symbol_map.PEPE`, all `strategy.*` startup/stop/gate/runtime keys, and all `nui.*` keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

Bar stream
  |
  +-- 1h BarType
  |     +-- _process_1h()
  |     +-- update _S1h state
  |     +-- maintain informative trend/filter fields
  |     +-- _exit_signal_1h()
  |
  +-- 15m BarType
        +-- _process_15m()
        +-- update _S15 state
        +-- _update_adx()
        +-- compute quickie/scalp/adx_smas/awesome_macd/gettin_moist/hlhb
        +-- _entry_filter_1h()
        +-- _g1_ok()
        +-- _g9_ok_15m()
        +-- _rc1_ok()
        +-- _sl_entry_blocked()
        +-- DailyPnLKillMixin
        +-- _flush_signal_queue()
        +-- _open_position()

ORDER FLOW

_open_position()
  |
  +-- open-count/capacity check
  +-- equity and size calculation
  +-- market BUY order
  +-- pending entry metadata
  +-- submit_order()
        |
        +-- fill: attach _EntryMeta and report open
        +-- reject/cancel/expire: pending cleanup

_close_position()
  |
  +-- reason from 1h exit, stop, or strategy signal
  +-- market SELL order
  +-- pending exit context
  +-- fill closes metadata and reports PnL
```

## Diagram 1 - Strategy Logic Diagram

```text
+---------------------------+
| START on_start            |
+---------------------------+
             |
             v
+---------------------------+
| Init lifecycle/NUI/PG     |
| Subscribe pair 15m LAST   |
| Subscribe pair 1h LAST    |
| Subscribe BTC 1h for G1   |
| Preload BTC 1h=4800+100   |
| Preload pair 1h=250       |
| Preload pair 15m=500+100  |
+---------------------------+
             |
             v
+---------------------------+
| on_bar route by timeframe |
+---------------------------+
             |
             v
      +----------------+
      | 1h pair bar?   |
      +----------------+
      |YES        |NO
      v           v
+---------------------------+ +-------------------------+
| Apply 1h indicators       | | 15m pair bar            |
| SSL: TR max formula       | +-------------------------+
| ATR14 Wilder alpha=1/14   |             |
| SMAhigh10+ATR, SMAlow10-ATR|            v
| hlv=1 if C>SMAhigh+ATR    | +-------------------------+
| hlv=-1 if C<SMAlow-ATR    | | Update 15m indicators   |
| ssl_up/down from hlv      | | HL2=(open+close)/2      |
| Tenkan20=(maxH20+minL20)/2| | ADX14 Wilder, DI+/DI-   |
| Kijun60=(maxH60+minL60)/2| | MACD EMA12-EMA26, SIG9  |
+---------------------------+ | AO=SMA5(HL2)-SMA34(HL2)|
      |                       | TEMA9=3*E1-3*E2+E3     |
      v                       | BB20 close +/-2*std     |
+----------+                  | SMA200 close            |
| END bar  |                  | EMA5 high, EMA5 low     |
+----------+                  | STOCHF K5, D=SMA3(K)   |
                              | RSI10 Wilder on HL2     |
                              | EMA5/EMA10 close        |
                              | SMA3/SMA6 close         |
                              | green=C>O streak        |
                              | ROC6=(C/C[-6]-1)*100    |
                              | vol_not=C*volume        |
                              +-------------------------+
                                          |
                                          v
                                    +---------------+
                                    | Preloading?   |
                                    +---------------+
                                    |YES       |NO
                                    v          v
                                 +------+ +----------------+
                                 | END  | | Position open? |
                                 +------+ +----------------+
                                          |YES       |NO
                                          v          v
+-----------------------------------+ +-------------------------+
| Exit priority 1: hard stop        | | bar_count_15m >= 500?  |
| close <= entry*(1-0.10)           | +-------------------------+
+-----------------------------------+ |NO        |YES
|YES              |NO                 v          v
v                 v                +------+ +-------------------------+
+---------------+ +----------------------+ | END  | | All warmup gates?      |
| SELL market    | | Exit priority 2     | +------+ | 1h entry filter        |
| IOC reduce_only| | 1h exit signal      |          | G9/SLGate live toggles |
| reason=STOP    | +----------------------+          | daily kill             |
+---------------+ |YES          |NO                 +-------------------------+
                  v             v                   |NO             |YES
           +---------------+ +-----------+           v               v
           | SELL market   | | HOLD      |        +------+ +----------------------+
           | IOC reduce    | | END bar   |        | END  | | Any signal true?    |
           | reason=EXIT1H | +-----------+        | bar  | +----------------------+
           +---------------+                      +------+ |NO        |YES
                                                              v          v
                                                           +------+ +----------------------+
                                                           | END  | | Open count < max?   |
                                                           | bar  | +----------------------+
                                                           +------+ |NO        |YES
                                                                    v          v
                                                                 +------+ +------------------+
                                                                 | END  | | BUY market IOC   |
                                                                 | bar  | | qty=equity/max   |
                                                                 +------+ | /price*SL size   |
                                                                          | quantized        |
                                                                          +------------------+
```

```text
STRATEGY LOGIC EXTENSION - 1H ENTRY FILTER

+---------------------------+
| Entry filter 1h           |
+---------------------------+
             |
             v
+---------------------------+
| ssl_up and ssl_dn ready?  |
+---------------------------+
|NO           |YES
v             v
+---------+ +---------------------------+
| BLOCK   | | ssl_up > ssl_dn?          |
+---------+ +---------------------------+
            |NO           |YES
            v             v
         +---------+ +---------------------------+
         | BLOCK   | | len(highs)>=6 and any     |
         | END bar | | high[i]>high[i-1] in      |
         +---------+ | last 5 bars?              |
                     +---------------------------+
                     |NO           |YES
                     v             v
                  +---------+ +---------------------------+
                  | BLOCK   | | Tenkan20 > Kijun60?      |
                  +---------+ +---------------------------+
                              |NO           |YES
                              v             v
                           +---------+ +---------------------------+
                           | BLOCK   | | Cloud ready?              |
                           +---------+ | senkou_a=(tenkan[-31]    |
                                       | +kijun[-31])/2            |
                                       | senkou_b=(maxH[-150:-30] |
                                       | +minL[-150:-30])/2        |
                                       +---------------------------+
                                       |NO              |YES
                                       v                v
                                  +----------+ +---------------------------+
                                  | PASS     | | close_1h > senkou_a AND  |
                                  | fail-open| | close_1h > senkou_b?     |
                                  +----------+ +---------------------------+
                                                 |NO          |YES
                                                 v            v
                                              +-------+ +---------+
                                              | BLOCK | | PASS    |
                                              +-------+ +---------+
```

```text
STRATEGY LOGIC EXTENSION - 1H EXIT FILTER

+-----------------------------+
| Exit filter 1h              |
| priority after 10% stop     |
+-----------------------------+
              |
              v
+-----------------------------+
| SSL bearish cross?          |
| prev_dn <= prev_up AND      |
| ssl_dn > ssl_up             |
+-----------------------------+
|NO              |YES
v                v
+---------+ +-----------------------------+
| HOLD    | | Tenkan/Kijun/close ready?   |
+---------+ +-----------------------------+
            |NO              |YES
            v                v
       +-----------+ +-----------------------------+
       | SELL      | | prev_tenkan>=kijun AND     |
       | conservative| tenkan<kijun?              |
       +-----------+ +-----------------------------+
                    |YES             |NO
                    v                v
              +-----------+ +-----------------------------+
              | SELL      | | close_1h < kijun60?        |
              +-----------+ +-----------------------------+
                             |YES             |NO
                             v                v
                       +-----------+ +-----------+
                       | SELL      | | HOLD      |
                       +-----------+ +-----------+
```

```text
STRATEGY LOGIC EXTENSION - ENTRY SIGNAL OR GATE

+----------------------------+  +----------------------------+
| Quickie                    |  | Scalp                      |
| ADX14 > 30                 |  | open < EMA5(low)           |
| TEMA9 < BB20 mid           |  | ADX14 > 30                 |
| TEMA9 > prev_TEMA9         |  | fastK5 < 30                |
| SMA200 close > close       |  | fastD3 < 30                |
| all current closed 15m bar |  | prevK <= prevD AND K > D   |
+----------------------------+  +----------------------------+
             |                               |
             +---------------+---------------+
                             |
                             v
+----------------------------+  +----------------------------+
| ADX_SMAS                   |  | Awesome MACD               |
| ADX14 > 25                 |  | MACD line > 0              |
| prev_SMA3 <= prev_SMA6     |  | prev_AO <= 0               |
| SMA3 close > SMA6 close    |  | AO > 0                     |
+----------------------------+  +----------------------------+
             |                               |
             +---------------+---------------+
                             |
                             v
+----------------------------+  +----------------------------+
| Gettin Moist               |  | HLHB                       |
| green streak >= 3          |  | prev_RSI10 <= 50           |
| prev_MACD <= prev_SIG      |  | RSI10 > 50                 |
| MACD > SIG                 |  | prev_EMA5 <= prev_EMA10    |
| ROC6 > mean(ROC6 history)  |  | EMA5 > EMA10               |
| close > mean(open last 12) |  | ADX14 > 25                 |
+----------------------------+  +----------------------------+
             |                               |
             +---------------+---------------+
                             |
                             v
                    +----------------+
                    | OR any signal  |
                    +----------------+
                    |NO        |YES
                    v          v
                 +------+ +----------------+
                 | END  | | Entry allowed  |
                 +------+ +----------------+
```

## Diagram 2 - Signal And System Flow Diagram

```text
+----------------------+ raw 15m/1h +------------------+ normalized +----------------------+
| Binance USDT-M feed  | ---------> | Binance adapter  | ---------> | NT DataEngine       |
+----------------------+            +------------------+            +----------------------+
          |                                  |                                  |
          | mark prices                      | execution reports                | routed bars
          v                                  v                                  v
+----------------------+           +-------------------+              +----------------------+
| Mark price cache     |           | ExecutionEngine   |              | on_bar dispatcher    |
| for uPnL/equity      |           | lifecycle events  |              | 1h vs 15m            |
+----------------------+           +-------------------+              +----------------------+
                                                                              |
                                     +----------------------------------------+------------------+
                                     |                                                           |
                                     v                                                           v
                           +----------------------+                                  +----------------------+
                           | 1h state             |                                  | 15m state            |
                           | SSL ATR14/SMA10      |                                  | ADX/MACD/AO/TEMA/    |
                           | Tenkan20/Kijun60     |                                  | BB/STOCH/RSI/EMA/SMA |
                           | Cloud alignment      |                                  | signal arrays        |
                           +----------------------+                                  +----------------------+
                                     |                                                           |
                                     | filter/exit state                                         | signal state
                                     +-------------------------------+---------------------------+
                                                                     |
                                                                     v
+----------------------+ warmup DB +-------------------+      +----------------------+
| SQLite candles DB    | --------> | preload_from_db   | ---> | Same 1h/15m buffers  |
| 1h and 15m rows      |           | no trading orders |      | before live trading  |
+----------------------+           +-------------------+      +----------------------+
                                                                     |
                                                                     | entry/exit intent
                                                                     v
+----------------------+ portfolio +-------------------+ qty/order +----------------------+
| Portfolio/cache      | --------> | Position manager  | --------> | OrderFactory        |
| positions_open gate  |           | max_open_trades   |           | market IOC          |
+----------------------+           +-------------------+           +----------------------+
                                                                     |
                                                                     | submit_order
                                                                     v
                                                           +----------------------+
                                                           | Binance exchange    |
                                                           | BUY entry           |
                                                           | SELL reduce_only    |
                                                           +----------------------+
                                                                     |
                                                                     | fills/reject/cancel/expire
                                                                     v
                                                           +----------------------+
                                                           | fill_handlers       |
                                                           | pending entry/exit  |
                                                           | metadata cleanup    |
                                                           +----------------------+
                                                                     |
                                      +------------------------------+----------------+
                                      |                                               |
                                      v                                               v
                            +----------------------+                       +----------------------+
                            | Position state       |                       | PG/NUI reporting     |
                            | entry_price, tag,    |                       | open/close/PnL       |
                            | open symbol gate     |                       +----------------------+
                            +----------------------+
```

```text
SIGNAL FLOW EXTENSION - ORDER FEEDBACK

+--------------------------+
| Entry trigger            |
| any 15m signal true AND  |
| 1h filter true AND gates |
+--------------------------+
           |
           v
+--------------------------+
| Entry order              |
| type=market IOC BUY      |
| qty=(equity/max_open)    |
| / close * SL size mult   |
| instrument.make_qty      |
+--------------------------+
           |
           v
+--------------------------+
| Partial/full fill        |
| on_order_filled          |
| pending_entry_ctx match  |
| fill_handlers finalize   |
+--------------------------+
           |
           v
+--------------------------+
| Position feedback        |
| _positions[canon]=entry  |
| cache.positions_open     |
| blocks new entries       |
+--------------------------+
           |
           v
+--------------------------+
| Exit order               |
| type=market IOC SELL     |
| reduce_only=True         |
| trigger=STOP or EXIT_1H  |
+--------------------------+
           |
           v
+--------------------------+
| Exit fill or rejection   |
| fill: metadata/PG close  |
| reject/cancel/expire:    |
| fill_handlers cleanup    |
+--------------------------+
           |
           v
+--------------------------+
| Restart/reconnect        |
| preload buffers from DB  |
| NT cache is position     |
| truth for open gating    |
+--------------------------+
```

## Data Boundary

- Current supported cadence: 15m decision bars plus 1h informative bars.
- Runtime data sources: Binance futures live bars, SQLite cold-start preload, PG universe discovery, Redis MessageBus, PG/NUI reporting.
- Consumer required cadence: 15m strategy loop plus 3 minute NUI heartbeat.
- Known boundary gaps from evidence: container health is unhealthy; this doc did not inspect logs or DB timestamps to identify the health failure cause.

## Phase 3 Strategy-Accounting Hook — 2026-10-29

At source commit `7de4d936`, `_open_position` keeps the existing S3 readiness and margin checks first, then runs the shared frozen-allocation comparison and records a shadow `ENTRY_INTENT` before pending-entry registration and submit. `STRATEGY_ACCOUNTING_MODE` defaults to `off`; shadow failures are diagnostic and do not block the entry or change its `initial_equity / max_open_trades` submitted quantity. Exits/reductions are unchanged. Exact fills are published by the shared bridge using native client-order, venue-order, trade, position, instrument, side, and commission identity; complete isolated signed-leg funding evidence is published separately. The runner was not recreated at the deployment checkpoint, so this is source behavior, not a claim of active/soaked display or enforcement.
