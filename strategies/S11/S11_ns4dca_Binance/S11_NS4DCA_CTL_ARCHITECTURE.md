# S11 NS4DCA CTL Architecture

Evidence date: 2026-06-06.

This document covers live NT-v3 service `ns4dca-ctl` / container `nt-v3-ns4dca-ctl`, strategy id `ns4dca_ctl_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/ns4dca-ctl.yml`
- Strategy config: `ns4dca_ctl_nt_config.yaml`
- Strategy code: `Newstrategy4dcaCTL_NT.py`
- Core files: `core/config.py`, `core/indicators.py`, `core/signals.py`
- Imported shared modules: `hard_floor_stop`, `fill_handlers`, `entry_drift_warn`, `log_truth`, `daily_pnl_kill_mixin`, `order_lifecycle_mixin`, `sl_gate_mixin`, `order_sizing`, `position_metadata_mixin`, `risk_state`, `trade_logging`
- Docker state observed 2026-06-06: `nt-v3-ns4dca-ctl` was `Up 41 hours (healthy)`

## Runtime Topology

```text
nt-v3-ns4dca-ctl
  |
  +-- run.py --demo --config S11/.../ns4dca_ctl_nt_config.yaml
        |
        +-- Binance SPOT data/exec clients
        +-- NETTING OMS
        +-- explicit SPOT load_ids from static universe
        +-- Redis MessageBus autotrim 15m
        +-- NUIBridgeActor
        +-- Newstrategy4dcaCTL_NTStrategy
              |
              +-- core.indicators
              +-- core.signals
              +-- quote-tick midpoint cache for UPNL
              +-- shared fill handlers
```

## Config Contract

The YAML resolves `strategy_path` to `Newstrategy4dcaCTL_NT:Newstrategy4dcaCTL_NTStrategy`, `config_path` to `Newstrategy4dcaCTL_NT:Newstrategy4dcaCTL_NTConfig`, and account to `spot`.

The NT contract uses NETTING OMS, `timeout_connection: 300`, native stop capability, external order claims, reconciliation, a 300 second position check interval to reduce dust warnings, sidecar-backed instrument loading, Redis MessageBus, and no cache database. The MessageBus autotrim is 15 minutes because the strategy subscribes quote ticks for the entire universe and can produce high Redis stream volume.

The strategy is long-only spot CTL mode on 5m bars with a large static universe. Config notes say this explicit universe avoids slow `load_all` spot instrument loads. Dynamic SPOT discovery exists as an inactive path unless `universe` is emptied and RC1/market-cap settings are enabled.

## Strategy Components

```text
Newstrategy4dcaCTL_NTConfig
_S11EntryMetadata
_OpenPosition / position metadata
Newstrategy4dcaCTL_NTStrategy
  -> DailyPnLKillMixin
  -> OrderLifecycleMixin
  -> PositionMetadataMixin
  -> SLGateMixin
  -> Strategy

core.config
  -> static universe, fees, stake, stoploss floor
  -> BUY/SELL/NFI/V10/DCA/trailing/deadfish parameters

core.indicators
  -> HA, BB, RSI, Fisher, EMA, HMA, PMAX, VWAP, CTI, RMI, CCI, CMF, ROCR, Williams %R

core.signals
  -> DIP, Break, ClucHA, NFIX39, NFIX29, local_uptrend, VWAP, NFINext44,
     NFINext37, NFINext7, sell, deadfish, Fisher trend, trail exits
```

## Bar And Entry Flow

```text
incoming bar
  |
  +-- 1h bar:
  |     + per-pair 1h buffers
  |     + BTC 1h buffers
  |     + _update_btc_gates()
  |
  +-- 5m bar:
        + 5m OHLCV buffers
        + warmup gate
        + if open: _check_exit()
        + if flat and capacity: _check_entry()
              |
              +-- G1 BTC SMA-200d entry block (code path present; YAML disabled)
              +-- G9 rolling 30d spot notional gate
              +-- compute cached 5m indicators
              +-- compute/expand 1h indicators
              +-- compute_entry_signals()
              +-- choose highest-priority signal tag
              +-- S13 clucha bear fallback gate
              +-- S14 nfix29 BTC EMA200 slope fallback gate
              +-- 5-bar liquidity gate
              +-- market BUY
```

The highest-priority signal tag is selected from the signal booleans produced by `compute_entry_signals`. The configured gates can replace `clucha_signal` or `nfix29` with fallback tags if BTC regime checks fail. CTL mode does not use DCA safety orders; DCA FR2/BR2 settings exist in `core/config.py` as reference/backtest modes.

## Exit Flow

```text
open position
  |
  +-- stoploss floor at -12%
  +-- trail_target_1 / trail_target_2
  +-- indicator exits:
        + sell1/sell2 EMA/HMA/RSI exits
        + deadfish exit
        + Fisher trend exit
  |
  +-- _close_position()
        + resolve qty from operator override, venue free qty, PG live_trades,
          NT cache, or metadata
        + floor qty through quantize_qty_to_step
        + enforce min notional
        + market SELL
```

## Fill And Recovery Flow

- Entry fills delegate to `shared.fill_handlers.handle_entry_fill` in live mode.
- Shared final-fill handling writes the open trade and submits hard-floor protection.
- Exit fills cancel the hard-floor stop using the venue-form instrument key.
- `on_save`/`on_load` persist metadata and equity snapshot; open positions are reconciled from NT cache instead of blindly restored.
- `_reconcile_open_positions` removes stale/orphan metadata and detaches dust positions below min notional.
- `warn_on_currently_open_drift` checks open-position drift after startup recovery.

## Quote Tick And UPNL Flow

```text
Binance spot quote tick
  |
  +-- on_quote_tick()
        + extract midpoint
        + cache latest mark by instrument_id
        + _current_equity() uses midpoint for live uPnL
```

The config enables `upnl_stream_enabled` by default and the code subscribes quote ticks so equity is not stuck on last completed 5m close.

## Risk And Operations

- Max open trades: 15.
- Stake reference from core config: fixed CTL stake size.
- `risk_state_persistence_enabled` can preserve peak equity across restarts, but YAML sets it false.
- Docker health checks `/tmp/ns4dca_ctl_nt_health` under 7200 seconds.
- Redis autotrim is 15 minutes because quote-tick stream volume is explicitly called out in config comments.

## Complete Module Inventory

Runtime/container modules: `strategies.d/ns4dca-ctl.yml`, container `nt-v3-ns4dca-ctl`, `run.py`, Binance SPOT data/exec clients, NETTING OMS, Redis MessageBus with 15m autotrim, NUIBridgeActor, SDK mount, sidecar/ops mount, PG/Binance/Telegram secrets, health file `/tmp/ns4dca_ctl_nt_health`.

Static source imports in `Newstrategy4dcaCTL_NT.py`:

```text
stdlib: time, pathlib.Path, logging, sqlite3, os, sys, gc, collections.deque,
        dataclasses.dataclass, typing.Optional
third-party: numpy, pandas
Nautilus: StrategyConfig, TimeEvent, Bar, BarSpecification, BarType, QuoteTick,
          BarAggregation, OrderSide, OrderStatus, PriceType, TimeInForce,
          OrderCanceled, OrderDenied, OrderExpired, OrderFilled, OrderRejected,
          InstrumentId, PositionId, Price, Strategy
shared: cancel_hard_floor_stop, fill_handlers, warn_on_currently_open_drift,
        admit_cache_position, fetch_log_truth_keys, DailyPnLKillMixin,
        OrderLifecycleMixin, SLGateMixin, quantize_qty_to_step,
        PositionMetadataMixin, load_peak, save_peak, record_open
local core.config: BUY_PARAMS, SELL_PARAMS, NFI_PARAMS, SIGNAL_PARAMS, TRAIL_PARAMS,
                   STAKE_AMOUNT, STOPLOSS_FLOOR, MIN_NOTIONAL_USDT, UNIVERSE,
                   UNIVERSE_BLACKLIST, LIQUIDITY_LOOKBACK_BARS,
                   LIQUIDITY_MULTIPLE_CTL
local core.indicators: compute_all_5m, compute_all_1h, ema
local core.signals: compute_entry_signals, sig_exit_trail
```

Core module details:

```text
core/config.py
  time ranges, 5m/1h timeframe constants, static universe, blacklist,
  fees, stake, initial equity, min notional, stoploss floor, buy/sell/NFI/V10
  parameters, DCA mode dictionaries, trail/deadfish/liquidity settings.

core/indicators.py
  numpy indicator implementations for HA, BB, RSI, Fisher, EMA, HMA, PMAX,
  VWAP, CTI, RMI, CCI, CMF, ROCR, Williams %R and 1h expansion support.

core/signals.py
  entry functions for dip, break, clucha, nfix39, nfix29, local_uptrend,
  vwap, nfi44, nfi37, nfi7; exit functions for sell, deadfish, Fisher trend,
  and trail exits.
```

Config-key inventory: runner fields, all NT spot/NETTING/adapter/exec/risk/data/message-bus keys, static universe list, risk-state persistence, G1/G9 and fleet gate keys, dynamic universe inactive keys, meme blacklist, and all NUI keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

1h bar
  |
  +-- buffer pair 1h OHLCV
  +-- if BTC: update BTC EMA200, EMA200 slope, SMA200d G1 state

5m bar
  |
  +-- buffer pair 5m OHLCV
  +-- warmup gate
  +-- if open:
  |     +-- _check_exit()
  |           +-- STOPLOSS_FLOOR
  |           +-- sig_exit_trail()
  |           +-- _check_indicator_exits()
  |                 +-- sell1/sell2
  |                 +-- deadfish
  |                 +-- Fisher trend
  |           +-- _close_position()
  |
  +-- if flat and capacity:
        +-- G1 BTC SMA-200d (only when g1_enabled is true)
        +-- G9 rolling 30d notional
        +-- _get_5m_indicators()
        +-- _compute_1h_scalars_expanded()
        +-- compute_entry_signals()
        +-- priority tag selection
        +-- S13 clucha bear fallback
        +-- S14 nfix29 slope fallback
        +-- liquidity gate
        +-- _open_position()

ORDER FLOW

_open_position()
  |
  +-- recovery guard
  +-- if dry_run: mutate _open_positions and log
  +-- if live:
        +-- resolve spot InstrumentId
        +-- quantize_qty_to_step(STAKE_AMOUNT / price)
        +-- order_factory.market(BUY, IOC)
        +-- register_pending_entry(_S11EntryMetadata)
        +-- submit_order()
              |
              +-- OrderFilled final slice:
                    +-- fill_handlers.handle_entry_fill()
                    +-- hard-floor submitted by shared finalizer
                    +-- record_open()
                    +-- metadata peak_price/size_usdt updated
              +-- reject/deny/cancel/expire:
                    +-- fill_handlers rejection/cancel handlers
                    +-- pending context cleanup

_close_position()
  |
  +-- resolve qty from:
        operator override -> venue free qty -> PG live_trades qty ->
        NT cache quantity -> metadata size/price
  +-- quantize_qty_to_step()
  +-- min-notional check
  +-- order_factory.market(SELL, IOC)
  +-- register_pending_exit()
  +-- submit_order(position_id if managed)
        |
        +-- OrderFilled:
              +-- cancel_hard_floor_stop(venue-form key)
              +-- detach metadata
              +-- compute PnL
              +-- PG/NUI close update
```

## Diagram 1 - Strategy Logic Diagram

```text
+----------------------------+
| START on_start             |
+----------------------------+
             |
             v
+----------------------------+
| Subscribe pair 5m bars     |
| Subscribe pair 1h bars     |
| BTC 1h gate buffers        |
| Warmup MIN 220 bars        |
+----------------------------+
             |
             v
+----------------------------+
| on_bar                     |
+----------------------------+
             |
             v
      +----------------+
      | 1h bar?        |
      +----------------+
      |YES        |NO
      v           v
+--------------------------+ +-------------------------+
| Buffer 1h OHLCV          | | Buffer 5m OHLCV         |
| if BTC: EMA200 and       | | bars_processed += 1     |
| slope24 gate             | +-------------------------+
+--------------------------+             |
      |                                  v
      v                         +----------------+
+----------+                    | bars >= 220?   |
| END bar  |                    +----------------+
+----------+                    |NO        |YES
                                v          v
                             +------+ +----------------+
                             | END  | | Position open? |
                             +------+ +----------------+
                                      |YES       |NO
                                      v          v
+---------------------------------+ +--------------------------+
| Update peak=max(peak,close)     | | Not pending and cap<15? |
| profit=(close-entry)/entry      | +--------------------------+
+---------------------------------+ |NO        |YES
              |                    v          v
              v                 +------+ +--------------------------+
+---------------------------------+    | END  | | Compute 5m indicators  |
| profit <= -0.12?                |    +------+ | and 1h scalars          |
+---------------------------------+             +--------------------------+
|YES        |NO                                      |
v           v                                       v
+---------+ +---------------------------------+ +--------------------------+
| SELL    | | Trail exit?                     | | Entry signal matrix     |
| stop    | | trail1 profit .10-.40 down .03 | | DIP, BREAK, CLUCHA,    |
+---------+ | trail2 profit .04-.11 down .015| | NFIX39, NFIX29,        |
            | ((max-entry)/100)>profit+down  | | LOCAL_UPTREND, VWAP,   |
            +---------------------------------+ | NFI44, NFI37, NFI7      |
            |YES        |NO                    +--------------------------+
            v           v                                |
       +---------+ +---------------------------------+    v
       | SELL    | | Static exit sell1?              | +----------------+
       | trail   | | profit>0, C>HMA50,              | | Any signal?    |
       +---------+ | C>MA22*1.010, RSI>50,           | +----------------+
                   | RSI_fast>RSI_slow               | |NO        |YES
                   +---------------------------------+ v          v
                   |YES        |NO                 +------+ +------------------------+
                   v           v                  | END  | | Select highest priority|
              +---------+ +---------------------------------+ +------------------------+
              | SELL    | | Static exit sell2?              |           |
              | sell1   | | profit>0, C>HMA50,              |           v
              +---------+ | C>MA22*1.014, RSI_fast>slow     | +------------------------+
                          +---------------------------------+ | tag clucha and BTC     |
                          |YES        |NO                    | close<=EMA200?          |
                          v           v                     +------------------------+
                     +---------+ +---------------------------------+ |YES      |NO
                     | SELL    | | Deadfish?                       | v         v
                     | sell2   | | profit<-0.063, C<EMA200,        | +-------------------+ +----------------------+
                     +---------+ | bb_width<0.043, C>BBmid*0.954, | | fallback non-     | | keep tag             |
                                 | vol12<vol24*2.37, CMF<0        | | clucha or END     | +----------------------+
                                 +---------------------------------+ +-------------------+          |
                                 |YES        |NO                                               v
                                 v           v                                      +-------------------------+
                            +---------+ +---------------------------------+        | tag nfix29 and BTC     |
                            | SELL    | | Fisher trend?                  |        | EMA200 slope24<=0?     |
                            | deadfish| | fisher>0.464057, HA highs fall,|        +-------------------------+
                            +---------+ | HA close falls, EMA3>HA close,|        |YES       |NO
                                        | HA close*1.090921>BBmid, vol>0|        v         v
                                        +---------------------------------+ +-------------------+ +------------------+
                                        |YES        |NO                   | fallback non      | | Liquidity gate   |
                                        v           v                    | nfix29/clucha or  | | mean close*vol   |
                                   +---------+ +----------+              | END               | | last5 >= 1000    |
                                   | SELL    | | hold     |              +-------------------+ +------------------+
                                   | fisher  | +----------+                                      |NO      |YES
                                   +---------+                                                   v        v
                                                                                               +------+ +------------------+
                                                                                               | END  | | BUY market IOC   |
                                                                                               +------+ +------------------+
```

```text
STRATEGY LOGIC EXTENSION - EXACT ENTRY SIGNAL VALUES

+------------------------------+
| DIP all AND                  |
| RMI17 mom4 < 49              |
| CCI25 <= -116                |
| StochRSI K < 32              |
| BB delta > 0.025             |
| BB width > 0.095             |
| HA closedelta > C*15/1000    |
| C < BB lower3 * 0.995        |
| ROC 1h < 10                  |
| BB width 1h < 1.074          |
+------------------------------+

+------------------------------+
| BREAK all AND                |
| BB delta > 0.025             |
| BB width > 0.095             |
| HA closedelta > C*15/1000    |
| C < BB lower3 * 0.999        |
| ROC 1h < 10                  |
| BB width 1h < 1.30           |
+------------------------------+

+------------------------------+
| CLUCHA all AND               |
| ROCR 1h > 0.526              |
| prev BB lower2 40 > 0        |
| BB delta cluc > HA close*.049|
| HA closedelta > HA close*.017|
| tail < BB delta cluc*1.146   |
| HA close < prev BB lower2 40 |
| close > sup_level_1h*0.88    |
| HA close < prev HA close     |
+------------------------------+

+------------------------------+
| NFIX39 all AND               |
| EMA200 > EMA200[-12]*1.01    |
| EMA200 > EMA200[-48]*1.07    |
| prev BB lower2 40 > 0        |
| BB delta cluc > close*.056   |
| closedelta > close*.01       |
| tail < BB delta cluc*.5      |
| close < prev BB lower2 40    |
| close <= prev close          |
| close > EMA50*.912           |
+------------------------------+

+------------------------------+
| NFIX29 all AND               |
| close > sup_level_1h*.72     |
| close < EMA16*.982           |
| EWO < -10.0                  |
| CTI < -0.9                   |
+------------------------------+

+------------------------------+
| Local uptrend all AND        |
| EMA26 > EMA12                |
| EMA26-EMA12 > open*.022      |
| prev EMA26-prev EMA12 > O/100|
| close < BB lower2*.999       |
| closedelta > close*15/1000   |
+------------------------------+

+------------------------------+
| VWAP all AND                 |
| close < vwap_low             |
| tcp4 > 0.053                 |
| tcp4 < 0.25                  |
| CTI < -0.8                   |
| RSI < 35 RSI84<60 RSI112<60 |
| volume > 0                   |
| EMA200 > EMA200[-288]        |
| close > rolling_48h_high*.65 |
+------------------------------+

+------------------------------+
| NFI44 all AND                |
| close < EMA16*.982           |
| EWO < -18.143                |
| CTI < -0.8                   |
| Williams R 480 1h < -75      |
| volume > 0                   |
+------------------------------+

+------------------------------+
| NFI37 all AND                |
| PMAX > pmax_thresh           |
| close < SMA75*.98            |
| EWO > 9.8                    |
| RSI < 56                     |
| CTI < -0.7                   |
+------------------------------+

+------------------------------+
| NFI7 all AND                 |
| EMA26 > EMA12                |
| EMA26-EMA12 > open*.030      |
| prev EMA26-prev EMA12 > O/100|
| CTI < -0.89                  |
+------------------------------+
```

```text
STRATEGY LOGIC EXTENSION - EXIT, GATES, AND SIZING

+------------------------------+
| Exit priority                |
| 1 stoploss_floor             |
| profit <= -0.12              |
| 2 trail target 1             |
| 0.10 <= profit < 0.40        |
| ((peak-entry)/100) >         |
| profit + 0.03                |
| 3 trail target 2             |
| 0.04 <= profit < 0.11        |
| ((peak-entry)/100) >         |
| profit + 0.015               |
| 4 sell1/sell2 static exit    |
| 5 deadfish                   |
| 6 fisher trend               |
+------------------------------+

+------------------------------+
| Static exit sell1            |
| profit > 0                   |
| close > HMA50                |
| close > MA22*1.010           |
| RSI > 50                     |
| RSI_fast > RSI_slow          |
+------------------------------+

+------------------------------+
| Static exit sell2            |
| profit > 0                   |
| close > HMA50                |
| close > MA22*1.014           |
| RSI_fast > RSI_slow          |
+------------------------------+

+------------------------------+
| Deadfish exit all AND        |
| profit < -0.063              |
| close < EMA200               |
| BB width < 0.043             |
| close > BB middle2*0.954     |
| volume_mean12 < mean24*2.37  |
| CMF < 0                      |
+------------------------------+

+------------------------------+
| Fisher exit all AND          |
| fisher > 0.46405736994786184 |
| HA high <= prev HA high      |
| prev HA high <= HA high[-2]  |
| HA close <= prev HA close    |
| EMA3 HA close > HA close     |
| HA close*1.0909210168690215  |
| > BB middleband              |
| volume > 0                   |
+------------------------------+

+------------------------------+
| Entry disqualifiers          |
| bars_processed < 220         |
| open_count >= 15             |
| pending entry exists         |
| tag clucha and BTC<=EMA200   |
| unless fallback signal exists|
| tag nfix29 and BTC EMA200    |
| 24-bar slope <= 0 unless     |
| fallback signal exists       |
| mean(C*V last5) < 1000       |
+------------------------------+

+------------------------------+
| Position sizing              |
| stake=100 USDT               |
| qty=100/price                |
| instrument.make_qty          |
| fee=0.0004                   |
| leverage=1.0                 |
| market IOC BUY entry         |
| market IOC SELL reduce_only  |
| No DCA in CTL mode           |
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
| pair 5m bars             |
| pair 1h bars             |
| BTC 1h bars              |
| quote ticks for uPnL     |
+--------------------------+
           |
           v
+--------------------------+
| Transformations          |
| 5m compute_all_5m        |
| 1h compute_all_1h        |
| if 1h warmup <480 use    |
| neutral scalar defaults  |
| expand latest 1h scalar  |
| across current 5m vector |
+--------------------------+
           |
           v
+--------------------------+
| Entry order              |
| market IOC BUY           |
| trigger=priority signal  |
| after S13/S14 fallback   |
| and liquidity gate       |
+--------------------------+
           |
           v
+--------------------------+
| Hard floor stop          |
| hard_floor_pct=0.12      |
| shared finalizer submits |
| exchange-level stop      |
| after entry fill         |
+--------------------------+
           |
           v
+--------------------------+
| Exit order               |
| market IOC SELL          |
| reduce_only=True futures |
| qty resolution includes  |
| override, PG, NT cache,  |
| metadata size/price      |
+--------------------------+
           |
           v
+--------------------------+
| Feedback and restart     |
| PositionMetadataMixin    |
| persists metadata        |
| NT cache is live truth   |
| quote tick updates uPnL  |
| exit fill cancels floor  |
| and detaches metadata    |
+--------------------------+
```

## Data Boundary

- Current supported cadence: 5m base bars, 1h indicators, quote ticks for UPNL.
- Runtime sources: Binance spot live bars/quote ticks, static YAML universe, optional dynamic discovery path, Redis MessageBus, PG/NUI state.
- Consumer required cadence: 5m strategy loop, quote-tick UPNL updates, 3 minute NUI heartbeat.
- Known boundary gaps from evidence: no max timestamp query or quote-tick stream freshness audit was run.

## Phase 3 Strategy-Accounting Hook — 2026-10-29

At source commit `7de4d936`, `_open_position` preserves S11 Spot readiness and ownership checks, then runs the shared frozen-allocation comparison and records a shadow `ENTRY_INTENT` before pending-rung/order submit. `STRATEGY_ACCOUNTING_MODE` defaults to `off`; shadow failures are diagnostic, do not block, and do not change the current fixed-stake submitted quantity. Exits/reductions are unchanged. The shared bridge records exact Spot fill/fee evidence with canonical `position_side=BOTH`, including exits whose native position ID has a directional suffix; it does not infer ownership from symbol/time. The runner was not recreated at the deployment checkpoint, so no active/soaked display or enforcement is claimed.
