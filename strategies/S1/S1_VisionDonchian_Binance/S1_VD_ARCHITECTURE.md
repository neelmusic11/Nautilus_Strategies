# S1 VD Architecture

Evidence date: 2026-06-06.

This document covers the live NT-v3 service `s1-vd` / container `nt-v3-s1-vd`, strategy id `s1_vd_binance_nt`.

## Evidence Inventory

- Live compose fragment: `/home/neelesh/NT-V3/strategies.d/s1-vd.yml`
- Strategy config: `s1_vd_nt_config.yaml`
- Strategy code: `VisionDonchianV1C_NT.py`
- Shared modules imported by code: `hard_floor_stop`, `log_truth`, `order_sizing`, `daily_pnl_kill_mixin`, `order_lifecycle_mixin`, `position_metadata_mixin`, `sl_gate_mixin`, `futures_risk`, `position_id`, `risk_state`, `trade_logging`
- Runner: `/home/neelesh/Nautilus_Strategies/strategies/run.py`
- Docker state observed 2026-06-06: `nt-v3-s1-vd` was `Up 4 days (healthy)` on image `nt-v3-nautilus-runner:latest`

## Runtime Topology

```text
NT-V3 strategies.d/s1-vd.yml
  |
  | docker service: nt-v3-s1-vd
  | command: python /app/strategies/run.py --demo --config ...
  v
/app/strategies/run.py
  |
  | reads strategy_path/config_path/account from YAML
  | patches/probes instrument-provider sidecar
  | validates DBV3 startup gates and secrets
  | builds Binance USDT-M futures data/exec clients
  | builds TradingNodeConfig, Redis MessageBus, NUIBridgeActor
  v
NautilusTrader TradingNode
  |
  +--> VisionDonchianV1C_NTStrategy
  |      + on_start: universe/history/funding/NUI/PG/subscriptions
  |      + on_bar: regime, Donchian signal, stop, gates, entry/exit
  |      + on_event/order callbacks: pending cleanup and state changes
  |      + on_save/on_load: restart recovery state
  |
  +--> NUIBridgeActor
  |      + in-memory MessageBus subscription
  |      + PG live_trades/order_events/portfolio stats
  |
  +--> Redis MessageBus database
         + nt-v3-cdc-translator consumes canonical NT-core events
```

## Config Contract

`s1_vd_nt_config.yaml` resolves `strategy_path` to `VisionDonchianV1C_NT:VisionDonchianV1C_NTStrategy`, `config_path` to `VisionDonchianV1C_NT:VisionDonchianV1C_NTConfig`, and `account` to `futures`.

The NT contract uses HEDGING OMS, Binance futures native stop/trailing-stop capabilities, external order claims, native stop flattening, execution reconciliation, filtered external/manual reports, order-book audits, position snapshots, cache purges, mark-price portfolio valuation, first partial-bar skipping, Redis MessageBus publishing, and NT save/load state.

The strategy contract is long-only on `1h` Binance futures bars. It uses a dynamic universe when `universe: []`, `initial_equity: 400.0`, `max_open_trades: 10`, `donchian_n: 1200`, `atr_len: 72`, `atr_mult: 3.5`, `stoploss: 0.20`, `btc_sma_bars: 4800`, funding crowding thresholds, volume-gated universe with `min_daily_notional_usdt: 1000000.0`, `min_history_months: 12`, regime leverage A/B/C/D, and fleet gate fields for NUI uniformity. Several gate toggles are documented in the YAML as no-ops in V1C; the code still imports `SLGateMixin`.

## Strategy Components

```text
VisionDonchianV1C_NTConfig
  -> validates all YAML strategy fields with forbid_unknown_fields=True

_NullNUIClient
  -> local fallback when SDK/NUI wiring is unavailable

OpenPosition
  -> in-memory open-position state: entry, qty/size, stop/trailing fields

_S1EntryMetadata
  -> position metadata persisted by PositionMetadataMixin

FundingState
  -> rolling funding rates and percentile thresholds

PendingEntryContext
  -> symbol/order context while entry order is outstanding

VisionDonchianV1C_NTStrategy
  -> DailyPnLKillMixin
  -> OrderLifecycleMixin
  -> PositionMetadataMixin
  -> SLGateMixin
  -> Nautilus Strategy
```

## Startup Flow

```text
on_start
  -> initialize NUI and PG clients
  -> discover universe from DB when config universe is empty
  -> filter universe by minimum listing/history age
  -> load historical bars for Donchian, ATR, BTC regime, volume gates
  -> load funding-rate history
  -> register instruments and bar subscriptions
  -> subscribe mark prices for futures uPnL/stop logic
  -> initialize daily PnL kill baseline and risk-state peak
  -> apply leverage by computed BTC regime
  -> start heartbeat timer
```

## Data And Signal Flow

```text
1h bar
  |
  +--> symbol normalization
  +--> per-symbol OHLCV buffers
  +--> BTC regime buffers if BTC
  +--> Wilder ATR update
  +--> Donchian channel calculation
  +--> open-position stop/trailing checks
  +--> entry candidate if flat
          |
          +--> BTC SMA regime check
          +--> funding crowding check
          +--> min-history gate
          +--> G9 average daily notional check
          +--> capacity check
          +--> optional volume-sorted signal queue
          +--> market entry order
```

The entry condition is a Donchian breakout: price compared against a prior `donchian_n` channel, with ATR-derived stop sizing and BTC regime/leverage context. The config comments identify this as a WF-validated immutable Donchian signal. The strategy uses `_compute_donchian`, `_update_wilder_atr`, `_update_btc_regime`, `_compute_regime`, `_is_funding_crowded`, `_passes_volume_gate`, `_flush_signal_queue`, and `_enter_position`.

## Orders, Stops, And Exits

- Entry submits an NT market order and registers pending entry context.
- Quantity is floored by `quantize_qty_to_step`.
- Hedging position IDs are built through `build_hedging_position_id`.
- Catastrophic floor protection uses exchange-level stops through `hard_floor_stop`.
- Exit paths include ATR trailing stop, hard floor stop, operator force-exit, order rejection/denial cleanup, and NT position close events.
- `OrderLifecycleMixin` logs the full order lifecycle; strategy callbacks specialize fill/reject/cancel handling.
- `record_open` writes trade-open evidence to PG when fills finalize.

## Risk And Operational Controls

- Daily loss gate: `DailyPnLKillMixin` blocks new entries after configured intraday drawdown.
- Futures leverage: `futures_risk` configures strategy equity, margin checks, and per-symbol leverage.
- Restart state: `on_save`/`on_load` persist custom state and metadata; `risk_state.load_peak/save_peak` can preserve peak equity.
- NUI command path: force-exit callback resolves trade/symbol, cancels floor stop, and delegates close.
- Redis MessageBus: NT-core publishes events to Redis for `nt-v3-cdc-translator`.
- Docker health: compose checks `/tmp/s1_vd_nt_health` freshness under 7200 seconds.

## Complete Module Inventory

Runtime/container modules for this service:

```text
strategies.d/s1-vd.yml
  image: nt-v3-nautilus-runner:latest
  command: python /app/strategies/run.py --demo --config /app/strategies/S1/S1_VisionDonchian_Binance/s1_vd_nt_config.yaml
  networks: nautilus-net, strategy-net
  depends_on: postgres service_healthy
  mounts: strategies ro, nui/sdk ro, logs rw, sidecar CA/cert/key ro, ops ro
  tmpfs: /tmp, /app/nui_db
  env: PYTHONPATH, STRATEGY_MODE, PG DSN files, Redis host/port, sidecar mTLS vars
  secrets: Binance API key/secret, pg_dsn, trading_ops_dsn, telegram_bot_token
  healthcheck: /tmp/s1_vd_nt_health

run.py
  probes instrument-provider sidecar
  installs sidecar-backed Binance instrument provider classes
  reads YAML with yaml.safe_load
  imports strategy/config classes with importlib
  validates NT config keys/capabilities
  builds external_order_claims
  injects NUI runtime fields into StrategyConfig
  builds DataEngine, RiskEngine, ExecEngine, MessageBus and optional Cache configs
  builds Binance futures data/exec clients
  attaches NUIBridgeActor
  publishes NUI runtime metadata
  starts/disposes TradingNode

external services
  nt-v3-postgres: PG strategy/NUI/canonical stores
  nt-v3-redis: Redis MessageBus stream backend
  nt-v3-cdc-translator: Redis stream consumer to canonical PG schema
  nt-v3-instrument-provider: sidecar mTLS exchangeInfo cache
  nt-v3-manager/NUI SDK: operator commands, dashboard, PG writes
```

Static source imports in `VisionDonchianV1C_NT.py`:

```text
stdlib: time, pathlib.Path, dataclasses.field/dataclass, json, logging, math, os, sys,
        collections.deque, datetime.datetime/timezone, typing.Optional
third-party: numpy, pandas
Nautilus: StrategyConfig, unix_nanos_to_dt, TimeEvent, Bar, BarSpecification,
          BarType, MarkPriceUpdate, BarAggregation, OrderSide, PositionSide,
          PriceType, TimeInForce, OrderCanceled, OrderDenied, OrderExpired,
          OrderFilled, OrderRejected, UUID4, ClientOrderId, InstrumentId,
          PositionId, Price, Strategy
shared: submit_hard_floor_stop, cancel_hard_floor_stop, admit_cache_position,
        fetch_log_truth_keys, quantize_qty_to_step, DailyPnLKillMixin,
        OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin,
        FuturesRiskError, configure, get_strategy_equity, set_symbol_leverage,
        build_hedging_position_id, load_peak, save_peak, record_open
```

Config-key inventory from `s1_vd_nt_config.yaml`: `strategy_path`, `config_path`, `account`, `nt.oms_type`, `nt.capabilities`, `nt.stop_flattening`, `nt.adapter`, `nt.exec_engine`, `nt.risk_engine`, `nt.portfolio`, `nt.data_engine`, `nt.message_bus`, `nt.save_state`, `nt.load_state`, `nt.log_component_levels`, all `strategy.*` Donchian/funding/history/leverage/regime/gate keys, and all `nui.*` keys.

## Expanded Signal And Order Flow

```text
SIGNAL FLOW

Binance 1h futures bars
  |
  +--> run.py DataEngine/BarType routing
        |
        +--> VisionDonchianV1C_NTStrategy.on_bar(bar)
              |
              +-- heartbeat file touch
              +-- _sym_from_bar()
              +-- append OHLCV to per-symbol buffers
              +-- if BTC:
              |     +-- _update_btc_regime()
              |     +-- _compute_regime()
              |     +-- _apply_regime_leverage_all() when needed
              |
              +-- if symbol has open position:
              |     +-- compute close/ATR trailing state
              |     +-- compare hard/trailing stop conditions
              |     +-- _exit_position(reason)
              |
              +-- if symbol flat:
                    +-- _compute_donchian(sym)
                    +-- _is_funding_crowded(sym)
                    +-- _passes_volume_gate(sym, close)
                    +-- _filter_universe_by_history()
                    +-- DailyPnLKillMixin gate
                    +-- max_open_trades capacity gate
                    +-- optional g7 signal queue
                    +-- _enter_position()

ORDER FLOW

_enter_position()
  |
  +-- get_strategy_equity()
  +-- regime leverage and leverage_buffer produce target notional
  +-- cache.instrument(instrument_id)
  +-- quantize_qty_to_step()
  +-- build_hedging_position_id()
  +-- order_factory.market(BUY)
  +-- register pending order context + metadata
  +-- submit_order(order, position_id)
        |
        +-- on_order_filled(event)
              +-- record_open()
              +-- submit_hard_floor_stop()
              +-- update OpenPosition / metadata
              +-- NUI/PG report open
        +-- on_order_rejected/on_order_denied/on_order_canceled/on_order_expired
              +-- cleanup pending context
              +-- log lifecycle via OrderLifecycleMixin

_exit_position(reason)
  |
  +-- resolve NT position / metadata / operator price if applicable
  +-- cancel_hard_floor_stop() for normal close
  +-- order_factory.market(SELL)
  +-- submit_order(exit, position_id)
        |
        +-- on_position_closed/on_order_filled
              +-- compute PnL
              +-- NUI/PG report close
              +-- save risk peak when enabled
```

## Diagram 1 - Strategy Logic Diagram

```text
+-------------------------------+
| START on_start                |
+-------------------------------+
              |
              v
+-------------------------------+
| Init lifecycle components     |
| OrderLifecycleMixin           |
| PositionMetadataMixin         |
| SLGateMixin                   |
| DailyPnLKillMixin             |
| NUI/PG bootstrap              |
+-------------------------------+
              |
              v
+-------------------------------+
| Resolve universe              |
| config universe minus         |
| LUNA,LUNC,USTC,BNB            |
| else PG discovery             |
+-------------------------------+
              |
              v
+-------------------------------+
| Subscribe 1h LAST bars        |
| Pair bars: all universe syms  |
| BTC bar: regime source        |
| Mark prices: uPnL cache       |
+-------------------------------+
              |
              v
+-------------------------------+
| Load warmup and gates         |
| OHLCV history into buffers    |
| Funding rates rolling_win=2000|
| G9 monthly universe if set    |
+-------------------------------+
              |
              v
+-------------------------------+
| on_bar current closed 1h bar  |
+-------------------------------+
              |
              v
+-------------------------------+
| Compute Donchian on prior bars|
| require len(close)>=1200      |
| dc_high=max close[t-1200:t-1] |
| dc_low=min close[t-1200:t-1]  |
| dc_mid=(dc_high+dc_low)/2     |
+-------------------------------+
              |
              v
+-------------------------------+
| Append current OHLCV          |
| prev_close=last close or C    |
| TR=max(H-L,abs(H-prev_close), |
|        abs(L-prev_close))     |
| ATR72 Wilder alpha=1/72       |
| seed=mean first 72 TR values  |
+-------------------------------+
              |
              v
        +---------------------+
        | Current symbol BTC? |
        +---------------------+
        |YES             |NO
        v                v
+--------------------------+ +--------------------------+
| Update BTC regime         | | Continue pair processing |
| BTC SMA uses prior 4800   | +--------------------------+
| 1h closes excluding now   |
| btc_is_bull=C>SMA4800    |
| Regime ATR rank uses      |
| ATR168 over hist 8760     |
| stable=rank<0.40          |
| A bull/stable lev=3.0     |
| B bull/chaotic lev=1.5    |
| C bear/stable lev=1.5     |
| D bear/chaotic lev=1.0    |
| max_leverage=3.0          |
+--------------------------+
        |                |
        +----------------+
              |
              v
        +------------------+
        | btc_is_bull?     |
        +------------------+
        |NO           |YES
        v             v
+-------------------------+ +-----------------------+
| For each open position  | | Continue this symbol  |
| submit exit reason      | +-----------------------+
| g1_bear_force_exit      |             |
+-------------------------+             v
        |                       +------------------+
        v                       | Position open?   |
+-------------------+          +------------------+
| END current bar   |          |YES          |NO
+-------------------+          v             v
+-------------------------------+ +-----------------------------+
| Update long management         | | Donchian ready?             |
| peak=max(old_peak,C)           | +-----------------------------+
| atr_stop_frac=0.20 default     | |NO             |YES
| if ATR valid and C>0:          | v               v
| stop_frac=min(3.5*ATR72/C,0.20)| +----------+ +----------------------+
| trail_stop=peak*(1-stop_frac)  | | END bar  | | C > dc_high?         |
+-------------------------------+ +----------+ +----------------------+
              |                                  |NO        |YES
              v                                  v          v
        +------------------+                  +------+ +----------------------+
        | C <= trail_stop? |                  | END  | | G9 mode?            |
        +------------------+                  | bar  | | none/rolling/monthly|
        |YES          |NO                     +------+ +----------------------+
        v             v                                      |
+-------------------+ +------------------+                  v
| SELL market IOC   | | C < dc_mid?      |       +----------------------------+
| reduce_only=True  | +------------------+       | G9 passes?                 |
| reason=atr_trail  | |YES          |NO          | none: pass                 |
+-------------------+ v             v           | rolling: n>=24 and         |
        |       +----------------+ +--------+    | avg_daily=sum(C*V)/n*24   |
        |       | SELL market IOC| | HOLD   |    | >=1000000                 |
        |       | reduce_only    | | END bar|    | monthly: sym in month set |
        |       | reason=dc_mid  | +--------+    +----------------------------+
        |       +----------------+              |NO             |YES
        |                |                      v               v
        +----------------+                   +------+ +----------------------+
                 |                            | END  | | Funding crowded?    |
                 v                            | bar  | +----------------------+
             +--------+                       +------+ |YES        |NO
             | END bar|                                v           v
             +--------+                             +------+ +----------------------+
                                                    | END  | | Daily kill blocks?  |
                                                    | bar  | | threshold=0.08      |
                                                    +------+ +----------------------+
                                                             |YES        |NO
                                                             v           v
                                                          +------+ +----------------------+
                                                          | END  | | SLGate blocks?      |
                                                          | bar  | | S13/S14/G2/G9/etc   |
                                                          +------+ +----------------------+
                                                                   |YES        |NO
                                                                   v           v
                                                                +------+ +----------------------+
                                                                | END  | | Open longs < 10?    |
                                                                | bar  | +----------------------+
                                                                +------+ |NO        |YES
                                                                         v          v
                                                                      +------+ +----------------------+
                                                                      | END  | | Size long entry     |
                                                                      | bar  | | equity=get_strategy |
                                                                      +------+ | deploy=eq*(1-0.20) |
                                                                               | slot=deploy/10       |
                                                                               | notional=slot*regime |
                                                                               | qty=notional/C       |
                                                                               | quantize to lot step |
                                                                               +----------------------+
                                                                                         |
                                                                                         v
                                                                               +----------------------+
                                                                               | BUY market IOC       |
                                                                               | HEDGING PositionId   |
                                                                               | no take-profit order |
                                                                               | exits software driven|
                                                                               +----------------------+
                                                                                         |
                                                                                         v
                                                                               +----------------------+
                                                                               | Fill updates metadata|
                                                                               | and submits hard     |
                                                                               | floor stop separately|
                                                                               +----------------------+
```

```text
STRATEGY LOGIC EXTENSION - FUNDING AND ENTRY DISQUALIFIERS

+-------------------------------+
| Funding current_rate          |
| rates deque maxlen=2000       |
| pct99=percentile(99)          |
| pct95=percentile(95)          |
| median=median(rates)          |
+-------------------------------+
              |
              v
        +------------------+
        | current > median?|
        +------------------+
        |YES          |NO
        v             v
+-------------------+ +-------------------+
| persist += 1      | | persist = 0       |
+-------------------+ +-------------------+
        |             |
        +-------------+
              |
              v
        +-------------------------+
        | current > pct99?        |
        +-------------------------+
        |YES              |NO
        v                 v
+---------------------+ +-------------------------------+
| Block long entry    | | persist>=6 and current>pct95? |
+---------------------+ +-------------------------------+
                         |YES              |NO
                         v                 v
                  +----------------+ +----------------+
                  | Block entry    | | Funding passes |
                  +----------------+ +----------------+

+-------------------------------+
| No partial exits in code       |
| No take-profit limit in code   |
| Price gaps through stop:       |
| next closed 1h bar triggers    |
| market SELL at available price |
+-------------------------------+
```

## Diagram 2 - Signal And System Flow Diagram

```text
+----------------------+ raw bars +------------------+ normalized bars +----------------------+
| Binance USDT-M feed  | -------> | Binance adapter  | --------------> | NT DataEngine       |
| 1h LAST OHLCV        |          | symbol map 1000* |                 | BarType 1-HOUR-LAST |
+----------------------+          +------------------+                 +----------------------+
          |                                |                                      |
          | mark prices                    | execution reports                    | routed closed bars
          v                                v                                      v
+----------------------+       +--------------------+                  +----------------------+
| MarkPriceUpdate      |       | NT ExecutionEngine |                  | Strategy on_bar      |
| latest mark cache    |       | order lifecycle    |                  | no resampling        |
+----------------------+       +--------------------+                  +----------------------+
                                           ^                                      |
                                           |                                      | OHLCV append
                                           |                                      v
+----------------------+ funding rows +-------------------+             +----------------------+
| PG marketdata        | -----------> | Funding loader    | ----------> | FundingState deque  |
| load_funding_rates_s1|              | rolling_win=2000  |             | pct gates           |
+----------------------+              +-------------------+             +----------------------+
                                                                                 |
                                                                                 | signal state
                                                                                 v
+----------------------+ warmup bars +-------------------+             +----------------------+
| SQLite/PG candles    | ----------> | Cold-start replay | ----------> | Close/high/low/vol  |
| 1h pair and BTC      |             | before live bars  |             | ATR/regime buffers  |
+----------------------+             +-------------------+             +----------------------+
                                                                                 |
                                                                                 | entry or exit intent
                                                                                 v
+----------------------+ equity/pos +--------------------+ sized qty  +----------------------+
| Portfolio/cache      | ---------> | Risk and sizing   | ---------> | OrderFactory        |
| open positions gate  |            | max_long=10       |            | market IOC          |
+----------------------+            +--------------------+            +----------------------+
                                                                                 |
                                                                                 | submit_order
                                                                                 v
                                                                       +----------------------+
                                                                       | Binance exchange    |
                                                                       | BUY entry / SELL    |
                                                                       | reduce_only exit    |
                                                                       +----------------------+
                                                                                 |
                                                                                 | fill/reject/cancel
                                                                                 v
                                                                       +----------------------+
                                                                       | Lifecycle handlers  |
                                                                       | filled/rejected/    |
                                                                       | canceled/expired    |
                                                                       +----------------------+
                                                                                 |
                                         +---------------------------------------+------------------+
                                         |                                                          |
                                         v                                                          v
                              +----------------------+                               +----------------------+
                              | Position metadata    |                               | PG/NUI trade state   |
                              | entry_price, peak,   |                               | open/close/PnL       |
                              | stop_frac, positionId|                               +----------------------+
                              +----------------------+
                                         |
                                         | gates future entries by open symbol/count
                                         v
                              +----------------------+
                              | Next on_bar position |
                              | management branch    |
                              +----------------------+
```

```text
SIGNAL FLOW EXTENSION - ORDER AND RESTART FEEDBACK

+-------------------------+
| Entry order             |
| type=market IOC BUY     |
| trigger=C>dc_high and   |
| all gates pass          |
+-------------------------+
           |
           v
+-------------------------+
| Partial fill event?     |
+-------------------------+
|YES             |NO
v                v
+-------------------------+ +-------------------------+
| fill_handlers update    | | wait for fill/reject/   |
| cumulative position     | | cancel/expire event     |
| hard-floor coverage     | +-------------------------+
| cancel/resubmit floor   |
+-------------------------+
           |
           v
+-------------------------+
| Exit order              |
| type=market IOC SELL    |
| reduce_only=True        |
| trigger=software exit   |
+-------------------------+
           |
           v
+-------------------------+
| Exit fill               |
| cancel hard-floor stop  |
| detach metadata         |
| log PG/NUI close        |
+-------------------------+
           |
           v
+-------------------------+
| Restart/reconnect       |
| on_load metadata        |
| NT cache positions_open |
| prevents duplicate      |
| entries after recovery  |
+-------------------------+
```

## Data Boundary

- Current supported cadence: 1h bars for strategy decisions; mark prices for futures uPnL.
- Runtime data sources: Binance live data through NT data client; historical market/funding data from configured DB/PG paths inside the strategy; Redis for NT MessageBus fanout; PG for NUI/trade state.
- Consumer required cadence: 1h strategy loop plus NUI heartbeat every 1 minute.
- Known boundary gaps from evidence: this document is static-code/config evidence; it did not query max candle timestamps or service logs beyond Docker health.
