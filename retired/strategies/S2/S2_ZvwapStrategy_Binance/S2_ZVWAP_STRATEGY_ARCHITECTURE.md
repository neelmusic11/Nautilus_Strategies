# S2 ZVWAP Strategy Architecture

Evidence date: 2026-06-06.

This document covers live NT-v3 service `s2-zvwap-strategy` / container `nt-v3-s2-zvwap-strategy`, strategy id `s2_zvwap_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/s2-zvwap-strategy.yml`
- Strategy config: `strategy_config.yaml`
- Strategy code: `ZvwapStrategy_NT.py`
- Imported shared modules: `boot_checks`, `daily_pnl_kill_mixin`, `futures_risk`, `nui_pg_wiring`, `order_lifecycle_mixin`, `position_metadata_mixin`, `sl_gate_mixin`
- Docker state observed 2026-06-06: `nt-v3-s2-zvwap-strategy` was `Up 3 days (healthy)`

## Runtime Topology

```text
nt-v3-s2-zvwap-strategy
  |
  +-- bind mounts /shared/master_data.sqlite as /mnt/data/master_data.sqlite
  +-- run.py --demo --config S2/.../strategy_config.yaml
        |
        +-- Binance USDT-M futures clients, HEDGING OMS
        +-- Redis MessageBus heartbeat/events
        +-- NUIBridgeActor and strategy-local NUI/PG wiring
        +-- ZvwapStrategy_NT
```

## Config Contract

`strategy_path` is `ZvwapStrategy_NT:ZvwapStrategy_NT`; `config_path` is `ZvwapStrategy_NT:ZvwapStrategyConfig`; `account` is `futures`.

The strategy is a long-only 5m ZVWAP z-score dip-buy port. The config uses dynamic PG-discovered universe, `db_path: /mnt/data/master_data.sqlite`, `initial_equity: 400.0`, `max_open_trades: 10`, fee `0.0005`, startup bars `168`, CTI/RSI/ZVWAP parameters, deadfish parameters, profit-exit thresholds, SLBT gates, daily kill, hard floor, position id prefix `S2-ZVWAP-`, and `allow_bnb_discount: false`.

## Strategy Components

```text
ZvwapStrategyConfig
_EntryMeta
_S5m
ZvwapStrategy_NT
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
  +--> _S5m rolling state
  +--> indicator update
  |     + z-vwap variants
  |     + CTI
  |     + RSI
  |     + Bollinger/deadfish fields
  |     + CMF/profit-exit fields
  |
  +--> exit check if position open
  |
  +--> entry check if flat
          |
          +-- G1 BTC SMA gate enabled
          +-- G9 $5M/day dynamic volume gate enabled
          +-- REG-V11 enabled
          +-- G7 volume-sorted signal queue enabled
          +-- capacity max 10
          +-- market BUY
```

The config describes the entry as an OR across `zvwap`, `zvwap2`, and `zvwap_pricedown`. The code maintains per-symbol 5m state, updates indicators on each bar, checks SLBT gates, queues entries when volume sorting is enabled, and submits a futures long entry if capacity and risk controls pass.

## Exit And Risk Flow

- Deadfish parameters are configured for weak-trend exits.
- Custom profit exit uses `profit_exit_rsi`, `profit_exit_cmf`, and `profit_exit_min`.
- `hard_floor_pct: 0.12` provides catastrophic stop behavior.
- `DailyPnLKillMixin` blocks new entries after the daily threshold.
- `assert_bnb_burn_disabled` enforces commission-currency discipline when `allow_bnb_discount` is false.
- `get_strategy_equity` supplies equity for sizing and dashboard state.
- Docker health checks `/tmp/zvwap_5m_health` under 600 seconds.

## Complete Module Inventory

Runtime/container modules: `strategies.d/s2-zvwap-strategy.yml`, container `nt-v3-s2-zvwap-strategy`, `run.py`, Binance futures data/exec clients, HEDGING OMS, Redis MessageBus, NUIBridgeActor, SDK mount, ops/sidecar mount, PG secrets, Binance secrets, Telegram secret, SQLite cold-start mount `/shared/master_data.sqlite:/mnt/data/master_data.sqlite:ro`, health file `/tmp/zvwap_5m_health`.

Static source imports in `ZvwapStrategy_NT.py`:

```text
stdlib: logging, math, sqlite3, time, collections.deque, dataclasses.dataclass/field,
        pathlib.Path, typing.Optional
Nautilus: StrategyConfig, Bar, BarType, MarkPriceUpdate, BarAggregation,
          OrderSide, TimeInForce, InstrumentId, Strategy
shared: assert_bnb_burn_disabled, DailyPnLKillMixin, get_strategy_equity,
        init_nui_and_pg, register_force_exit_callback, OrderLifecycleMixin,
        PositionMetadataMixin, SLGateMixin
```

Config-key inventory: `strategy_path`, `config_path`, `account`, `nt.oms_type`, `nt.capabilities`, `nt.adapter`, `nt.exec_engine`, `nt.risk_engine`, `nt.portfolio`, `nt.data_engine`, `nt.message_bus`, `symbol_map.PEPE`, all `strategy.*` signal/deadfish/profit-exit/gate/runtime keys, and all `nui.*` keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

5m Binance futures bar
  |
  +--> on_bar()
        |
        +-- map BarType to canonical symbol
        +-- append open/high/low/close/volume into _S5m
        +-- _update_indicators()
        |     +-- ZVWAP/zscore family
        |     +-- CTI threshold
        |     +-- RSI buy threshold
        |     +-- tcp_percent_4 pricedown condition
        |     +-- deadfish/profit-exit indicators
        |
        +-- if position open:
        |     +-- profit exit check
        |     +-- deadfish exit check
        |     +-- stop/hard-floor logic
        |     +-- _close_position()
        |
        +-- if flat:
              +-- _g1_ok()
              +-- _g9_ok()
              +-- _rc1_ok()
              +-- _sl_entry_blocked()
              +-- DailyPnLKillMixin
              +-- max_open_trades
              +-- _flush_signal_queue() if G7 volume sort
              +-- _open_position()

ORDER FLOW

_open_position()
  |
  +-- get_strategy_equity()
  +-- cache.instrument()
  +-- order_factory.market(BUY, IOC)
  +-- register pending metadata
  +-- submit_order()
        |
        +-- on_order_filled: metadata finalization, PG/NUI open reporting
        +-- on_order_rejected/canceled/expired: pending cleanup

_close_position()
  |
  +-- resolve open position + metadata
  +-- order_factory.market(SELL, IOC)
  +-- submit_order()
  +-- fill callback updates PG/NUI close path
```

## Diagram 1 - Strategy Logic Diagram

```text
+--------------------------+
| START on_start           |
+--------------------------+
            |
            v
+--------------------------+
| Subscribe 5m pair bars   |
| Subscribe BTC 5m/1h gate |
+--------------------------+
            |
            v
+--------------------------+
| on_bar -> _process_5m    |
+--------------------------+
            |
            v
+--------------------------+
| Update indicators        |
| EMA13/55/200 alpha=2/(n+1)|
| ZVWAP(14)                |
| VWAP rolling(20)         |
| CTI(20)                  |
| RSI(14,84,112) Wilder   |
| BB(20,2) typical price   |
| CMF(20)                  |
| HA close=(O+H+L+C)/4     |
| HA open prev average     |
+--------------------------+
            |
            v
+--------------------------+
| Deadfish flag            |
| close<EMA200             |
| bb_width<0.031           |
| close>bb_mid*1.002       |
| cmf<0                    |
| ha_open>ha_close         |
+--------------------------+
            |
            v
      +----------------+
      | Preloading?    |
      +----------------+
      |YES        |NO
      v           v
+----------+ +----------------+
| END bar  | | bars >= startup|
+----------+ +----------------+
             |NO        |YES
             v          v
          +------+ +----------------+
          | END  | | Position open? |
          +------+ +----------------+
                   |YES        |NO
                   v           v
+----------------------------+ +--------------------------+
| profit=(C-entry)/entry     | | G1 enabled and BTC bear? |
+----------------------------+ +--------------------------+
       |                      |YES             |NO
       v                      v                v
+-------------------------+ +-----------+ +---------------------+
| C <= entry*(1-0.10)?    | | END bar   | | G9 volume ok?       |
+-------------------------+ +-----------+ +---------------------+
|YES        |NO                          |NO        |YES
v           v                            v          v
+---------+ +-------------------------+ +------+ +----------------------+
| SELL    | | deadfish exit?          | | END  | | Daily kill/SLGate?  |
| stop    | +-------------------------+ +------+ +----------------------+
+---------+ |YES        |NO                         |YES        |NO
            v           v                           v           v
       +----------+ +-------------------------+  +------+ +----------------------+
       | SELL     | | profit>=0.05 and       |  | END  | | Flat in NT/local?    |
       | deadfish | | RSI14<42 and CMF<-0.4? |  +------+ +----------------------+
       +----------+ +-------------------------+          |NO        |YES
                    |YES        |NO                      v          v
                    v           v                     +------+ +----------------------+
              +-----------+ +------+                  | END  | | Compute signals     |
              | SELL      | | hold |                  +------+ +----------------------+
              | profit    | +------+                            |
              +-----------+                                      v
                                                    +-----------------------------+
                                                    | zvwap signal?               |
                                                    | close<VWAP20                |
                                                    | tcp4>0.04                   |
                                                    | CTI<-0.087                  |
                                                    | RSI14<35                    |
                                                    | RSI84<60                    |
                                                    | RSI112<60                   |
                                                    | no deadfish last 4 bars     |
                                                    +-----------------------------+
                                                    |YES          |NO
                                                    v             v
                                               +---------+ +-----------------------------+
                                               | tag     | | zvwap2 signal?              |
                                               | zvwap   | | prev_zvwap<=-0.5            |
                                               +---------+ | zvwap>0 and prev<0          |
                                                     |     | EMA13>EMA55                 |
                                                     |     | close<VWAP20                |
                                                     |     +-----------------------------+
                                                     |     |YES          |NO
                                                     |     v             v
                                                     | +---------+ +-----------------------------+
                                                     | | tag     | | pricedown signal?           |
                                                     | | zvwap2  | | close<VWAP20                |
                                                     | +---------+ | tcp4>0.065                 |
                                                     |       |     | CTI<-0.8                   |
                                                     |       |     | RSI14<35 RSI84<60 RSI112<60|
                                                     |       |     | tcp72<0.45                 |
                                                     |       |     +-----------------------------+
                                                     |       |     |YES          |NO
                                                     |       |     v             v
                                                     |       | +-----------+ +---------+
                                                     |       | | tag       | | END bar |
                                                     |       | | pricedown | +---------+
                                                     |       | +-----------+
                                                     +-------+-------+
                                                             |
                                                             v
                                                   +--------------------+
                                                   | RC1 ok and cap ok? |
                                                   +--------------------+
                                                   |NO        |YES
                                                   v          v
                                                +------+ +------------------+
                                                | END  | | BUY market IOC   |
                                                +------+ +------------------+
```

```text
STRATEGY LOGIC EXTENSION - INDICATOR AND SIGNAL VALUES

+------------------------------+
| 5m current closed bar        |
| EMA13, EMA55, EMA200         |
| alpha=2/(period+1)           |
| ZVWAP period=14              |
| rolling VWAP period=20       |
| CTI period=20                |
| RSI14, RSI84, RSI112 Wilder  |
| BB period=20 std=2           |
| BB source=(H+L+C)/3          |
| CMF period=20                |
| HA close=(O+H+L+C)/4         |
| HA open first=(O+C)/2        |
| else=(prev_ha_open+prev_ha_close)/2|
+------------------------------+

+------------------------------+
| Exit priority when open      |
| 1 hard stop                  |
| C <= entry*(1-0.10)          |
| 2 deadfish                   |
| profit < -0.109             |
| close < EMA200              |
| BB width < 0.031            |
| close > BB mid * 1.002      |
| CMF < 0                     |
| HA open > HA close          |
| 3 profit exit               |
| profit >= 0.05              |
| RSI14 < 42                  |
| CMF < -0.4                  |
| All exits market SELL IOC   |
+------------------------------+

+------------------------------+
| Entry signal zvwap all AND   |
| close < VWAP20               |
| tcp4=(max(open last4)-C)/C   |
| tcp4 > 0.04                  |
| CTI20 < -0.087               |
| RSI14 < 35                   |
| RSI84 < 60                   |
| RSI112 < 60                  |
| no deadfish in last 4 bars   |
+------------------------------+

+------------------------------+
| Entry signal zvwap2 all AND  |
| no earlier signal selected   |
| prev_zvwap <= -0.5           |
| zvwap current > 0            |
| prev_zvwap < 0               |
| EMA13 > EMA55                |
| close < VWAP20               |
+------------------------------+

+------------------------------+
| Entry signal pricedown all AND|
| no earlier signal selected   |
| close < VWAP20               |
| tcp4 > 0.065                 |
| tcp72=(max(open last72)-C)/C |
| tcp72 < 0.45                 |
| CTI20 < -0.8                 |
| RSI14 < 35                   |
| RSI84 < 60                   |
| RSI112 < 60                  |
+------------------------------+

+------------------------------+
| Entry disqualifiers          |
| preloading true              |
| bar_count < startup_bars     |
| G1 enabled and BTC not bull  |
| G9 avg_daily < configured    |
| daily kill threshold=0.08    |
| SLGate blocks                |
| RC1 history not old enough   |
| open_count >= max_open_trades|
| NT cache already has position|
+------------------------------+

+------------------------------+
| Position sizing              |
| notional=initial_equity      |
| /max_open_trades*(1-fee)     |
| qty=notional/close           |
| qty*=SLGate size multiplier  |
| order=market IOC BUY         |
| No take-profit order         |
| No partial exit logic        |
| Stop gaps exit on next 5m    |
| evaluation by market SELL    |
+------------------------------+
```

## Diagram 2 - Signal And System Flow Diagram

```text
+----------------------+  5m/1h bars +---------------+ routed bars +----------------+
| Binance futures feed | ----------> | NT DataEngine | ----------> | ZvwapStrategy  |
+----------------------+             +---------------+             +----------------+
                                                                       |
                                                                       | OHLCV arrays
                                                                       v
+----------------------+  history/gates +----------------+       +----------------+
| SQLite/PG discovery  | -------------> | Universe/RC1   | ----> | Symbol states  |
+----------------------+                +----------------+       +----------------+
                                                                       |
                                                                       | indicator vectors
                                                                       v
+----------------------+  equity/pos +-------------------+ intent +----------------+
| Portfolio/cache      | ---------> | Risk/cap/gates    | -----> | OrderFactory   |
+----------------------+            +-------------------+        +----------------+
                                                                       |
                                                                       | BUY/SELL IOC
                                                                       v
+----------------------+ lifecycle +-------------------+ orders +----------------+
| Order event handlers | <------- | NT ExecutionEngine | -----> | Binance adapter|
+----------------------+          +-------------------+        +----------------+
          |                                  ^                          |
          | metadata/logs                    | fills/rejects            | exchange acks
          v                                  +--------------------------+
+----------------------+      +------------------+
| PG/NUI trade state   |      | Position metadata|
+----------------------+      +------------------+
```

```text
SIGNAL FLOW EXTENSION - DATA AND ORDER FEEDBACK

+--------------------------+
| Raw data                 |
| Binance futures 5m bars  |
| BTC gate bars            |
| SQLite warmup/preload    |
+--------------------------+
           |
           v
+--------------------------+
| Transformations          |
| map 1000* futures bases  |
| append OHLCV deques      |
| compute 5m indicators    |
| 1h/BTC gates aligned by  |
| latest closed gate bar   |
+--------------------------+
           |
           v
+--------------------------+
| Entry order              |
| market IOC BUY           |
| trigger=selected signal  |
| after all gates pass     |
+--------------------------+
           |
           v
+--------------------------+
| Exit order               |
| market IOC SELL          |
| reduce_only per position |
| trigger=stop/deadfish/   |
| profit/g1 force exit     |
+--------------------------+
           |
           v
+--------------------------+
| Fills and failures       |
| on_order_filled routes   |
| pending entry or exit    |
| rejected/canceled/expired|
| calls shared cleanup     |
+--------------------------+
           |
           v
+--------------------------+
| Feedback loop            |
| local _positions plus NT |
| cache gates new entries  |
| exit fill removes state  |
| restart uses preload and |
| NT cache for live truth  |
+--------------------------+
```

## Data Boundary

- Current supported cadence: 5m bars; BTC/regime gates depend on rolling BTC buffers.
- Runtime data sources: Binance live futures bars; SQLite `/mnt/data/master_data.sqlite` for cold-start preload; PG-discovered universe; Redis for MessageBus; PG/NUI for trade reporting.
- Consumer required cadence: 5m strategy loop plus 3 minute NUI heartbeat.
- Known boundary gaps from evidence: Docker status was checked, but no DB max timestamp or cold-start table audit was run.
