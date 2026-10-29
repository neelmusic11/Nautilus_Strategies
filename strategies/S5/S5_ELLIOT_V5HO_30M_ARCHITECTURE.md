# S5 Elliot V5HO 30m Architecture

Evidence date: 2026-06-06.

This document covers live NT-v3 service `s5-elliot-v5ho-30m` / container `nt-v3-s5-elliot-v5ho-30m`, strategy id `s5_elliotv5ho_30m_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/s5-elliot-v5ho-30m.yml`
- Strategy config: `strategy_config.yaml`
- Strategy code: `ElliotV5HO_30m_NT.py`
- Strategy core files: `core/aggregation.py`, `core/config.py`, `core/decisions.py`, `core/indicators.py`, `core/signals.py`
- Imported shared modules: `position_id`, `boot_checks`, `daily_kill`, `daily_pnl_kill_mixin`, `futures_risk`, `hard_floor_stop`, `indicator_health`, `nui_pg_wiring`, `order_lifecycle_mixin`, `position_metadata_mixin`, `sl_gate_mixin`
- Docker state observed 2026-06-06: `nt-v3-s5-elliot-v5ho-30m` was `Up 21 hours (unhealthy)`

## Runtime Topology

```text
nt-v3-s5-elliot-v5ho-30m
  |
  +-- /shared/master_data.sqlite -> /mnt/data/master_data.sqlite
  +-- run.py --demo --config S5/.../strategy_config.yaml
        |
        +-- config section `config:` -> ElliotV5HO_30m_NTConfig
        +-- Binance futures HEDGING clients
        +-- Redis MessageBus with 60m autotrim
        +-- NUIBridgeActor
        +-- ElliotV5HO_30m_NTStrategy
              |
              +-- Agg5to30 turns 5m feed into 30m bars
              +-- pair 1h trend state
              +-- BTC 1h trend state
              +-- core decisions/signals
```

## Config Contract

`strategy_path` is `ElliotV5HO_30m_NT:ElliotV5HO_30m_NTStrategy`; `config_path` is `ElliotV5HO_30m_NT:ElliotV5HO_30m_NTConfig`; account is `futures`.

The strategy is a long-only EWO dip-buy variant on 30m bars synthesized from a 5m feed. It includes dynamic volatility-adjusted low offset, pair 1h and BTC 1h trend filters used by the Entry-2 signal, ROI tiers, trailing stop, time-based exit, custom stop tightening, health filters, daily kill, hard floor, position id prefix `S5-E5HO30-`, and disabled UPNL streaming because no mark/quote subscription is wired. Fleet SLGate filters, including G1, are present in code/config but YAML-disabled for the current live configuration.

## Strategy Components

```text
ElliotV5HO_30m_NTConfig
S5EntryMetadata
_SymState
Agg5to30
ElliotV5HO_30m_NTStrategy
  -> DailyPnLKillMixin
  -> OrderLifecycleMixin
  -> PositionMetadataMixin
  -> SLGateMixin
  -> Strategy

core.signals
  -> dynamic_offset()
  -> health_ok()
  -> roi_should_exit()
  -> effective_stop()
  -> trailing_stop_triggered()
  -> time_exit_triggered()

core.decisions
  -> evaluate_entry()
  -> evaluate_exit()
```

## Signal Flow

```text
5m pair bar
  |
  +--> update 5m buffers
  +--> Agg5to30
        |
        +-- if 30m bar complete:
              + indicators on 30m stream
              + dynamic_offset = low_offset adjusted by ATR% regime
              + health_ok = quote volume / ATR pct / candle range filters
              + pair 1h EMA50 > EMA200 gate for capitulation entry
              + BTC 1h EMA50 > EMA200 gate for capitulation entry
              + evaluate_entry:
                    entry_1 classic dip: close < ema_buy * dyn_offset,
                    EWO > ewo_high, RSI < rsi_buy, health OK
                    entry_2 capitulation: close < ema_buy * dyn_offset,
                    EWO < ewo_low, pair+BTC uptrend, health OK
```

Exit priority from `core/decisions.py` is effective stop/custom stop, trailing stop, ROI, time exit, then mean-reversion signal `close > ema_sell * high_offset`.

## Risk And Operations

- Cold-start preload feeds 5m/1h data into strategy state before live bars.
- `on_save`/`on_load` persist strategy state for restart recovery.
- Daily kill uses PG-primary realized PnL plus equity checks.
- BNB burn preflight is configured via `allow_bnb_discount: false`.
- Entries are blocked by capacity and optional SL gates; most SL gate toggles are disabled in YAML.
- Redis MessageBus is trimmed at 60 minutes to control stream memory.
- Docker health checks `/tmp/elliotv5ho_30m_health` under 1500 seconds; observed status was unhealthy, so runtime cause needs log inspection.

## Complete Module Inventory

Runtime/container modules: `strategies.d/s5-elliot-v5ho-30m.yml`, container `nt-v3-s5-elliot-v5ho-30m`, `run.py`, Binance futures clients, Redis MessageBus, NUIBridgeActor, SDK mount, sidecar/ops mount, SQLite cold-start mount, PG/Binance/Telegram secrets, health file `/tmp/elliotv5ho_30m_health`.

Static source imports in `ElliotV5HO_30m_NT.py`:

```text
stdlib: json, logging, time, collections.deque, dataclasses.dataclass/field,
        pathlib.Path, typing.Optional
Nautilus: Bar, BarSpecification, BarType, BarAggregation, OrderSide,
          PositionSide, PriceType, TimeInForce, InstrumentId, PositionId, Strategy
shared: build_hedging_position_id, BootCheckError, assert_bnb_burn_disabled,
        get_strategy_realized_pnl_today, DailyPnLKillMixin, get_strategy_equity,
        cancel_hard_floor_stop, IndicatorRegistry, init_nui_and_pg,
        register_force_exit_callback, OrderLifecycleMixin, PositionMetadataMixin,
        SLGateMixin
local core: Agg5to30, ElliotV5HO_30m_NTConfig, S5EntryMetadata,
            evaluate_entry, evaluate_exit, register_btc_with_registry,
            register_pair_with_registry, dynamic_offset, health_ok
```

Core module details:

```text
core/aggregation.py: Agg5to30 5m-to-30m candle builder
core/config.py: StrategyConfig and metadata defaults
core/indicators.py: BTC and pair indicator registration
core/signals.py: dynamic_offset, health_ok, effective_stop, ROI, trailing, time-exit helpers
core/decisions.py: entry_1/entry_2 and exit priority engine
```

Config-key inventory: runner fields, all NT futures/Redis keys, all `config.*` 30m signal/trailing/ROI/time-exit/custom-stop/health/gate/runtime keys, and all `nui.*` keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

5m bar
  |
  +--> on_bar()
        |
        +-- if BTC 1h: _on_btc_1h() -> BTC trend indicators
        +-- if pair 1h: _on_pair_1h() -> pair EMA trend indicators
        +-- if pair 5m:
              +-- _update_pair_5m()
              +-- Agg5to30.add()
              +-- if 30m bar complete:
                    +-- _process_30m_bar()
                    +-- dynamic_offset(ATR%, low_offset, vol_k)
                    +-- health_ok(volume, ATR pct, candle range)
                    +-- evaluate_exit() if open
                    +-- evaluate_entry() if flat
                          +-- entry_1: EWO high dip + RSI
                          +-- entry_2: EWO low capitulation + pair/BTC 1h trend
                          +-- _g1_ok/_g9_ok/_rc1_ok/_sl_entry_blocked
                          +-- DailyPnLKillMixin/capacity
                          +-- _open_position()

ORDER FLOW

_open_position()
  |
  +-- build_hedging_position_id(prefix=S5-E5HO30-)
  +-- position notional from equity and config
  +-- market BUY
  +-- S5EntryMetadata stores entry tag, price, size, bars
  +-- submit_order()
        |
        +-- fill: PG/NUI open and metadata attach
        +-- reject/cancel/expire: cleanup and state reset

_close_position()
  |
  +-- reason from stop/custom_sl/trail_stop/roi/time_exit/signal
  +-- cancel hard floor
  +-- market SELL
  +-- fill closes PG/NUI row and metadata
```

## Diagram 1 - Strategy Logic Diagram

```text
+---------------------------+
| START on_start            |
+---------------------------+
             |
             v
+---------------------------+
| Subscribe pair 5m and 1h  |
| Subscribe BTC 1h          |
| Preload 5m=2400 1h=250    |
| BTC 1h=4800               |
+---------------------------+
             |
             v
+---------------------------+
| on_bar dispatch           |
+---------------------------+
             |
             v
      +----------------+
      | BTC 1h?        |
      +----------------+
      |YES        |NO
      v           v
+-----------------------+ +-----------------------+
| EMA50/EMA200 BTC 1h   | | Pair 1h or pair 5m?  |
| BTC SMA(4800) for G1  | +-----------------------+
+-----------------------+ |1h           |5m
      |                  v              v
      v          +----------------+ +----------------------+
+----------+     | EMA50/EMA200   | | Agg5to30 push OHLCV  |
| END bar  |     | pair 1h        | +----------------------+
+----------+     +----------------+          |
                       |                     v
                       v              +----------------+
                  +----------+        | 30m complete?  |
                  | END bar  |        +----------------+
                  +----------+        |NO        |YES
                                      v          v
                                   +------+ +-------------------------+
                                   | END  | | Update 30m indicators  |
                                   +------+ | EMA17, EMA39, EMA50    |
                                            | EMA200, RSI14 Wilder    |
                                            | ATR14 Wilder, EWO50/200 |
                                            +-------------------------+
                                                       |
                                                       v
                                             +-------------------+
                                             | Preloading?       |
                                             +-------------------+
                                             |YES        |NO
                                             v           v
                                          +------+ +----------------+
                                          | END  | | Position open? |
                                          +------+ +----------------+
                                                   |YES       |NO
                                                   v          v
+--------------------------------------------+ +--------------------------+
| peak=max(peak,close)                       | | bar_count_30m >= 400?   |
| profit=(close-entry)/entry                 | +--------------------------+
| eff_stop=0.005 if bars>=5 and profit<0.001| |NO        |YES
| else 0.189                                 | v          v
+--------------------------------------------+ +------+ +----------------------+
              |                                | END  | | all indicators ready?|
              v                                +------+ +----------------------+
+--------------------------------------------+          |NO        |YES
| close <= entry*(1-eff_stop)?               |          v          v
+--------------------------------------------+       +------+ +----------------------+
|YES         |NO                                      | END  | | quote_vol len >= 10? |
v            v                                       +------+ +----------------------+
+---------+ +---------------------------------------+          |NO        |YES
| SELL    | | profit>=0.03 and close <              |          v          v
| stop or | | peak*(1-0.005)?                       |       +------+ +----------------------+
| custom  | +---------------------------------------+       | END  | | SLGate toggles ok?  |
+---------+ |YES       |NO                                  +------+ +----------------------+
            v          v                                            |NO        |YES
       +---------+ +--------------------------------------+          v          v
       | SELL    | | ROI table hit?                       |       +------+ +----------------------+
       | trail   | | bars>=201 profit>=0.03               |       | END  | | SLGate/daily/cap ok?|
       +---------+ | bars>=87 profit>=0.086               |       +------+ +----------------------+
                   | bars>=40 profit>=0.132               |                |NO        |YES
                   | bars>=0 profit>=0.215                |                v          v
                   +--------------------------------------+             +------+ +----------------------+
                   |YES       |NO                                      | END  | | dyn offset           |
                   v          v                                       +------+ | ATR% ratio clipped   |
              +---------+ +--------------------------------------+             | low_offset 0.978     |
              | SELL    | | bars>=24 and profit<=-0.01?          |             | vol_k 0.02           |
              | ROI     | +--------------------------------------+             +----------------------+
              +---------+ |YES       |NO                                                   |
                          v          v                                                    v
                     +---------+ +--------------------------------------+        +----------------------+
                     | SELL    | | close > EMA39*1.011?                |        | health ok?           |
                     | time    | +--------------------------------------+        | qv>=200000          |
                     +---------+ |YES       |NO                                  | atr_pct<=0.10       |
                                 v          v                                   | candle_range<=0.12  |
                            +---------+ +------+                                +----------------------+
                            | SELL    | | hold |                                |NO        |YES
                            | signal  | +------+                                v          v
                            +---------+                                      +------+ +----------------------+
                                                                               | END  | | Entry 1?             |
                                                                               +------+ | C<EMA17*dyn          |
                                                                                      | | EWO>3.34             |
                                                                                      | | RSI14<60             |
                                                                                      | | health ok            |
                                                                                      | +----------------------+
                                                                                      |YES        |NO
                                                                                      v           v
                                                                                 +---------+ +----------------------+
                                                                                 | BUY e1  | | Entry 2?             |
                                                                                 +---------+ | C<EMA17*dyn          |
                                                                                       |     | EWO<-17.457          |
                                                                                       |     | pair EMA50>EMA200 1h |
                                                                                       |     | BTC EMA50>EMA200 1h  |
                                                                                       |     | health ok            |
                                                                                       |     +----------------------+
                                                                                       |     |YES        |NO
                                                                                       |     v          v
                                                                                       | +---------+ +---------+
                                                                                       | | BUY e2  | | END bar |
                                                                                       | +---------+ +---------+
                                                                                       +-----+
                                                                                             |
                                                                                             v
                                                                                    +------------------+
                                                                                    | BUY market IOC   |
                                                                                    +------------------+
```

```text
STRATEGY LOGIC EXTENSION - EXACT VALUES

+------------------------------+
| Aggregation                  |
| six 5m bars -> one 30m bar   |
| O=first O, H=max H, L=min L  |
| C=last C, V=sum V            |
+------------------------------+

+------------------------------+
| 30m indicators               |
| EMA buy=EMA17 close          |
| EMA sell=EMA39 close         |
| EMA50 close, EMA200 close    |
| RSI14 Wilder current*100     |
| ATR14 Wilder on H,L,C        |
| EWO=(EMA50-EMA200)/close*100 |
| Pair 1h EMA50/EMA200         |
| BTC 1h EMA50/EMA200          |
+------------------------------+

+------------------------------+
| Dynamic offset               |
| ATRpct=ATR14/close           |
| ATRpct_SMA=mean atr_pct_buf  |
| need len atr_pct_buf >= 10   |
| vol_ratio=clip(ATRpct/SMA,   |
| 0.5, 2.0)                    |
| dyn=clip(0.978 - 0.02*       |
| (vol_ratio-1), 0.90, 0.99)   |
+------------------------------+

+------------------------------+
| Health gate all pass         |
| quote_vol_mean_24h >= 200000 |
| ATRpct <= 0.10               |
| candle_range=(H-L)/C <= 0.12 |
| missing source values skip   |
| only that filter             |
+------------------------------+

+------------------------------+
| Entry 1 all AND              |
| close < EMA17 * dyn          |
| EWO > 3.34                   |
| RSI14 < 60                   |
| health gate true             |
+------------------------------+

+------------------------------+
| Entry 2 all AND              |
| close < EMA17 * dyn          |
| EWO < -17.457                |
| pair EMA50_1h > EMA200_1h    |
| BTC EMA50_1h > BTC EMA200_1h |
| health gate true             |
+------------------------------+

+------------------------------+
| Exit priority                |
| 1 stop/custom stop           |
| eff_stop=0.005 if bars>=5    |
| and profit<0.001 else 0.189  |
| exit if C<=entry*(1-eff_stop)|
| 2 trail if profit>=0.03 and  |
| C < peak*(1-0.005)           |
| 3 ROI tiers                  |
| 201:0.030 87:0.086           |
| 40:0.132 0:0.215             |
| 4 time exit                  |
| bars>=24 and profit<=-0.01   |
| 5 signal C > EMA39*1.011     |
+------------------------------+

+------------------------------+
| Position sizing/order        |
| size_usdt=initial_equity     |
| /max_open_trades*(1-fee)     |
| qty=size_usdt/entry_price    |
| instrument.make_qty          |
| market IOC BUY entry         |
| market IOC SELL reduce_only  |
| No partial exit logic        |
| No take-profit order         |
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
| Binance futures 5m bars  |
| pair 1h bars             |
| BTC 1h bars              |
+--------------------------+
           |
           v
+--------------------------+
| Transformation           |
| 5m Agg5to30              |
| 30m indicators on        |
| completed aggregate only |
| 1h EMA trend state       |
| aligned by latest 1h bar |
+--------------------------+
           |
           v
+--------------------------+
| Entry management         |
| pending entry registered |
| before submit_order      |
| market IOC BUY           |
| HEDGING PositionId       |
+--------------------------+
           |
           v
+--------------------------+
| Hard floor stop          |
| not bracket/OCO at entry |
| shared fill handler      |
| submits exchange stop    |
| after entry fill         |
+--------------------------+
           |
           v
+--------------------------+
| Partial fill handling    |
| fill handler sees each   |
| OrderFilled event        |
| cumulative metadata and  |
| hard floor coverage      |
+--------------------------+
           |
           v
+--------------------------+
| Restart feedback         |
| on_save/on_load persists |
| Agg5to30 state and       |
| position metadata        |
| NT cache gates duplicate |
| live entries             |
+--------------------------+
```

## Data Boundary

- Current supported cadence: 5m input bars aggregated to 30m decisions, with 1h pair/BTC trend bars.
- Runtime sources: Binance live futures bars, SQLite cold-start preload, Redis MessageBus, PG/NUI reporting.
- Consumer required cadence: 30m decision loop plus 3 minute NUI heartbeat.
- Known boundary gaps from evidence: container is unhealthy; this document did not inspect logs, data timestamps, or health-file contents.

## Phase 3 Strategy-Accounting Hook — 2026-10-29

At source commit `7de4d936`, `_open_position` preserves existing Elliot readiness and margin checks, then runs the shared frozen-allocation comparison and records a shadow `ENTRY_INTENT` before pre-submit shadow state, pending-entry registration, and submit. `STRATEGY_ACCOUNTING_MODE` defaults to `off`; shadow is fail-open, does not block the entry, and does not change the existing `initial_equity / max_open_trades` submitted quantity. Exits/reductions are unchanged. The shared bridge supplies immutable exact fill/fee identities and complete isolated signed-leg funding evidence; unprovable evidence remains unattributed. The runner was not recreated at the deployment checkpoint, so no active/soaked display or enforcement is claimed.
