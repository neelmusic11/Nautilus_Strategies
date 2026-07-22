# S8 Elliot V5HO 5m Architecture

Evidence date: 2026-06-06.

This document covers live NT-v3 service `s8-elliotv5ho-5m` / container `nt-v3-s8-elliotv5ho-5m`, strategy id `s8_elliotv5ho_5m_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/s8-elliotv5ho-5m.yml`
- Strategy config: `strategy_config.yaml`
- Strategy code: `ElliotV5HO_5m_NT.py`
- Imported shared modules: `boot_checks`, `daily_pnl_kill_mixin`, `futures_risk`, `nui_pg_wiring`, `order_lifecycle_mixin`, `position_metadata_mixin`, `sl_gate_mixin`
- Docker state observed 2026-06-06: `nt-v3-s8-elliotv5ho-5m` was `Up 3 days (healthy)`

## Runtime Topology

```text
nt-v3-s8-elliotv5ho-5m
  |
  +-- /shared/master_data.sqlite -> /mnt/data/master_data.sqlite
  +-- run.py --demo --config S8/.../strategy_config.yaml
        |
        +-- Binance futures HEDGING clients
        +-- Redis MessageBus
        +-- NUIBridgeActor
        +-- ElliotV5HO_NT
```

## Config Contract

`strategy_path` is `ElliotV5HO_5m_NT:ElliotV5HO_NT`; `config_path` is `ElliotV5HO_5m_NT:ElliotV5HOConfig`; account is `futures`.

The strategy is the 5m original ElliotV5HO, long-only, using EWO dip-buy with EMA offset, Freqtrade ROI exits, and trailing stop. It differs from S5 by staying pure 5m and not using the 30m dynamic low-offset plus 1h trend filter variant. Configured controls include startup bars `79`, buy/sell EMA windows, low/high offsets, EWO high/low thresholds, RSI buy threshold, stoploss, ROI tiers, trailing stop, G1 disabled universally, G9/G7 enabled, REG-V11 disabled pending BTC 365d 1h backfill and seeding validation, hard floor, daily kill, position id prefix `S8-ELLIOT-`, and UPNL streaming enabled.

## Strategy Components

```text
ElliotV5HOConfig
_EntryMeta
_S5m
ElliotV5HO_NT
  -> DailyPnLKillMixin
  -> OrderLifecycleMixin
  -> PositionMetadataMixin
  -> SLGateMixin
  -> Strategy
```

Main moving methods: `on_start`, `on_bar`, `_process_5m`, `_update_indicators`, `_open_position`, `_close_position`, `_g1_ok`, `_g9_ok`, `_flush_signal_queue`, `_rc1_ok`, `_load_first_bar_ts`, `_preload_from_db`, `on_mark_price`, and order callbacks.

## Signal Flow

```text
5m bar
  |
  +--> _S5m buffers
  +--> _update_indicators
        |
        +-- EMA buy/sell
        +-- EWO
        +-- RSI
        +-- trailing state
  |
  +--> if open: stop/ROI/trail/signal exit
  +--> if flat:
        +-- G1 BTC SMA gate (code path present; YAML disabled)
        +-- G9 $5M/day gate
        +-- REG-V11 size/regime gate (YAML disabled)
        +-- G7 volume-sorted queue
        +-- max 10 positions
        +-- market BUY
```

Entry is the classic 5m EWO dip-buy: price below EMA buy offset with EWO/RSI thresholds. Exit includes stoploss, ROI tiers, trailing-positive/trailing-offset behavior, and signal close logic inside the strategy.

## Risk And Operations

- Daily PnL kill blocks new entries after configured drawdown.
- BNB burn preflight verifies fee/commission assumptions.
- `get_strategy_equity` is used for sizing/equity state.
- NUI/PG wiring registers force-exit and heartbeat.
- `PositionMetadataMixin` tracks per-position entry metadata across fills.
- Docker health checks `/tmp/elliotv5ho_5m_health` under 600 seconds. The
  file is touched during `on_start`, every `on_bar`, and each NUI heartbeat so
  the container does not depend on the first 5m bar before reporting healthy.

## Complete Module Inventory

Runtime/container modules: `strategies.d/s8-elliotv5ho-5m.yml`, container `nt-v3-s8-elliotv5ho-5m`, `run.py`, Binance futures clients, Redis MessageBus, NUIBridgeActor, SDK mount, sidecar/ops mount, SQLite cold-start mount, PG/Binance/Telegram secrets, health file `/tmp/elliotv5ho_5m_health`.

Static source imports in `ElliotV5HO_5m_NT.py`:

```text
stdlib: logging, sqlite3, time, collections.deque, dataclasses.dataclass/field,
        pathlib.Path, typing.Optional
Nautilus: StrategyConfig, Bar, BarType, MarkPriceUpdate, BarAggregation,
          OrderSide, TimeInForce, InstrumentId, Strategy
shared: assert_bnb_burn_disabled, DailyPnLKillMixin, get_strategy_equity,
        init_nui_and_pg, register_force_exit_callback, OrderLifecycleMixin,
        PositionMetadataMixin, SLGateMixin
```

Config-key inventory: runner fields, all NT futures/Redis keys, `symbol_map.PEPE`, all 5m EWO signal/trailing/gate/runtime keys, and all NUI keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

5m futures bar
  |
  +--> on_bar()
        |
        +-- _process_5m(canon, bar)
        +-- _update_indicators()
        |     +-- EMA buy/sell
        |     +-- EWO high/low
        |     +-- RSI buy
        |     +-- trailing/stop state
        |
        +-- if open:
        |     +-- stoploss
        |     +-- trailing_positive/trailing_offset
        |     +-- signal exit
        |     +-- _close_position()
        |
        +-- if flat:
              +-- close < EMA buy * low_offset
              +-- EWO/RSI thresholds
              +-- _g1_ok()
              +-- _g9_ok()
              +-- _rc1_ok()
              +-- _sl_entry_blocked()
              +-- _flush_signal_queue()
              +-- _open_position()

ORDER FLOW

_open_position()
  |
  +-- equity and capacity check
  +-- market BUY
  +-- pending _EntryMeta
  +-- submit_order()
  +-- fill/reject/cancel callbacks update metadata and PG/NUI

_close_position()
  |
  +-- resolve open position
  +-- market SELL
  +-- submit_order()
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
| Subscribe pair 5m LAST    |
| Subscribe BTC 1h if gates |
| Preload startup+100 bars  |
+---------------------------+
             |
             v
+---------------------------+
| on_bar                    |
+---------------------------+
             |
             v
      +----------------+
      | BTC 1h bar?    |
      +----------------+
      |YES        |NO
      v           v
+----------------------+ +-----------------------+
| Append BTC close     | | _process_5m symbol    |
| SMA(4800) mean       | +-----------------------+
| bull=close>SMA       |             |
+----------------------+             v
      |                  +-----------------------+
      v                  | Update EMA17, EMA39, |
+----------+             | EMA50, EMA200         |
| END bar  |             | alpha=2/(n+1)         |
+----------+             | RSI14 Wilder          |
                         | vol_not=close*volume  |
                         +-----------------------+
                                      |
                                      v
                               +---------------+
                               | Preloading?   |
                               +---------------+
                               |YES       |NO
                               v          v
                            +------+ +----------------+
                            | END  | | bar_count>=79? |
                            +------+ +----------------+
                                     |NO       |YES
                                     v         v
                                  +------+ +----------------+
                                  | END  | | Position open? |
                                  +------+ +----------------+
                                           |YES        |NO
                                           v           v
+-------------------------------------+ +------------------------+
| Update peak=max(peak,close)         | | G1 YAML enabled + bear?|
| profit=(close-entry)/entry          | +------------------------+
+-------------------------------------+ |YES          |NO
              |                         v             v
              v                      +------+ +---------------------+
+----------------------------------+  | END  | | G9 daily notional? |
| close <= entry*(1-0.189)?        |  +------+ +---------------------+
+----------------------------------+           |NO        |YES
|YES          |NO                              v          v
v             v                             +------+ +----------------------+
+----------+ +------------------------------+ | END  | | Daily kill/SLGate?  |
| SELL     | | profit >= 0.03?              | +------+ +----------------------+
| hard_stop| +------------------------------+          |YES        |NO
+----------+ |NO        |YES                         v           v
             v          v                         +------+ +----------------------+
          +------+ +------------------------------+| END  | | Flat and indicators? |
          | hold | | close < peak*(1-0.005)?      |+------+ +----------------------+
          +------+ +------------------------------+         |NO        |YES
                   |YES        |NO                          v          v
                   v           v                         +------+ +-------------------------+
             +-----------+ +-----------------------------+ | END  | | EWO=(EMA50-EMA200)/C*100|
             | SELL      | | close > EMA39*1.011?        | +------+ +-------------------------+
             | trail_stop| +-----------------------------+                    |
             +-----------+ |YES         |NO                                  v
                           v            v                         +------------------------+
                       +--------+   +-------+                      | Signal 1?              |
                       | SELL   |   | hold  |                      | C < EMA17*0.978        |
                       | signal |   +-------+                      | EWO > 3.34             |
                       +--------+                                  | RSI14 < 60             |
                                                                   +------------------------+
                                                                   |YES        |NO
                                                                   v           v
                                                             +---------+ +------------------------+
                                                             | BUY tag | | Signal 2?              |
                                                             | sig1    | | C < EMA17*0.978        |
                                                             +---------+ | EWO < -17.457          |
                                                                  |      +------------------------+
                                                                  |      |YES        |NO
                                                                  |      v           v
                                                                  | +---------+ +---------+
                                                                  | | BUY tag | | END bar |
                                                                  | | sig2    | +---------+
                                                                  | +---------+
                                                                  +-----+
                                                                        |
                                                                        v
                                                               +------------------+
                                                               | RC1 and cap ok?  |
                                                               +------------------+
                                                               |NO        |YES
                                                               v          v
                                                            +------+ +------------------+
                                                            | END  | | BUY market IOC   |
                                                            +------+ +------------------+
```

```text
STRATEGY LOGIC EXTENSION - EXACT VALUES

+------------------------------+
| 5m indicators                |
| EMA17 close alpha=2/18       |
| EMA39 close alpha=2/40       |
| EMA50 close alpha=2/51       |
| EMA200 close alpha=2/201     |
| RSI14 Wilder                 |
| EWO=(EMA50-EMA200)/close*100 |
| vol_not=close*volume         |
+------------------------------+

+------------------------------+
| Entry signal 1 all AND       |
| flat in local and NT cache   |
| EMA17/EMA50/EMA200/RSI ready |
| close < EMA17 * 0.978        |
| EWO > 3.34                   |
| RSI14 < 60                   |
+------------------------------+

+------------------------------+
| Entry signal 2 all AND       |
| flat in local and NT cache   |
| EMA17/EMA50/EMA200/RSI ready |
| close < EMA17 * 0.978        |
| EWO < -17.457                |
+------------------------------+

+------------------------------+
| Exit priority when open      |
| 1 hard stop                  |
| close <= entry*(1-0.189)     |
| 2 trailing stop              |
| profit >= 0.03 arms trail    |
| peak=max(peak,close)         |
| trail_level=peak*(1-0.005)   |
| exit if close < trail_level  |
| ROI table before signal path |
| signal exit                  |
| close > EMA39 * 1.011        |
| all exits market SELL IOC    |
+------------------------------+

+------------------------------+
| Entry disqualifiers          |
| preloading true              |
| bar_count < 79               |
| G1 YAML enabled and BTC bear |
| G9 enabled and avg daily     |
| notional < 5000000           |
| daily kill threshold=0.08    |
| SLGate blocks                |
| RC1 fails if enabled         |
| open_count >= 10             |
+------------------------------+

+------------------------------+
| Position sizing              |
| qty_raw=(initial_equity/10)  |
| *(1-fee)/close               |
| qty_raw*=SLGate size mult    |
| instrument.make_qty          |
| entry=market IOC BUY         |
| exit=market IOC SELL reduce  |
| No take-profit order         |
| No partial exit logic        |
+------------------------------+
```

## Diagram 2 - Signal And System Flow Diagram

```text
+----------------------+ bars/marks +---------------+ routed data +-------------------+
| Binance USDT-M feed  | ---------> | NT DataEngine | ---------> | ElliotV5HO_5m     |
+----------------------+            +---------------+            +-------------------+
                                                                      |
                                                                      | OHLCV
                                                                      v
+----------------------+  preload   +----------------+          +-------------------+
| SQLite candles DB    | ---------> | Preload loop   | -------> | _S5m indicator    |
+----------------------+            +----------------+          | state/buffers     |
                                                                +-------------------+
                                                                      |
                                                                      | signal/order intent
                                                                      v
+----------------------+ positions +----------------+ sized order +----------------+
| NT Portfolio/cache   | --------> | Entry/exit     | ---------> | OrderFactory   |
+----------------------+           | gates/sizing   |            +----------------+
                                   +----------------+                   |
                                                                        | IOC order
                                                                        v
+----------------------+ events +-------------------+ API +------------------------+
| Fill/reject handlers | <---- | NT ExecutionEngine | --> | Binance execution     |
+----------------------+      +-------------------+     +------------------------+
          |                         |
          | metadata/logs           | position events
          v                         v
+----------------------+      +-------------------+
| PG/NUI state         |      | Metadata mixin    |
+----------------------+      +-------------------+
```

```text
SIGNAL FLOW EXTENSION - DATA AND ORDER FEEDBACK

+--------------------------+
| Raw data                 |
| Binance futures 5m bars  |
| optional BTC 1h gate     |
| SQLite preload bars      |
+--------------------------+
           |
           v
+--------------------------+
| Transformation           |
| map futures 1000* bases  |
| append 5m state          |
| update EMA/RSI/EWO       |
| no resampling            |
+--------------------------+
           |
           v
+--------------------------+
| Entry order              |
| market IOC BUY           |
| pending entry metadata   |
| submit_order             |
+--------------------------+
           |
           v
+--------------------------+
| Exit order               |
| market IOC SELL          |
| reduce_only=True         |
| pending exit metadata    |
+--------------------------+
           |
           v
+--------------------------+
| Fill feedback            |
| fill_handlers finalize   |
| entry/exit metadata      |
| PG/NUI reporting         |
| reject/cancel/expire     |
| cleans pending contexts  |
+--------------------------+
           |
           v
+--------------------------+
| Restart/reconnect        |
| preload rebuilds buffers |
| NT cache positions_open  |
| local _positions syncs   |
| if NT has position       |
+--------------------------+
```

## Data Boundary

- Current supported cadence: 5m strategy bars plus mark-price updates for UPNL.
- Runtime sources: Binance live futures bars/marks, SQLite cold-start preload, PG dynamic universe discovery, Redis MessageBus, PG/NUI reporting.
- Consumer required cadence: 5m strategy loop plus 3 minute NUI heartbeat. The
  Docker health file is written by both paths and once at startup.
- Known boundary gaps from evidence: no DB freshness query was run.
