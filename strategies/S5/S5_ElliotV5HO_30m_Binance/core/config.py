"""Config + entry metadata for SL-11 ElliotV5HO_30m (slot S5)."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from nautilus_trader.config import StrategyConfig


class ElliotV5HO_30m_NTConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    """SL-11 strategy configuration.

    Defaults match SLBT ElliotV5HO_30m_NT.py:95-165 verbatim. Port-time
    additions (daily_kill_threshold, hard_floor_pct, position_id_prefix,
    paper_mode) are documented at the bottom.
    """

    # --- Universe / venue / runtime ---
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"
    db_path: str = ""
    preload_end_ts_ns: int = 0
    initial_equity: float = 1_000.0     # placeholder; user sets at Gate 3 (§13.2)
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005

    # --- 30m signal params (SLBT verbatim) ---
    startup_bars: int = 400
    base_nb_candles_buy: int = 17
    base_nb_candles_sell: int = 39
    low_offset: float = 0.978
    vol_k: float = 0.02
    high_offset: float = 1.011
    ewo_high: float = 3.34
    ewo_low: float = -17.457
    rsi_buy: int = 60
    stoploss: float = 0.189

    # --- Trailing ---
    trailing_positive: float = 0.005
    trailing_offset: float = 0.03

    # --- ROI table ---
    roi_0: float = 0.215
    roi_40: float = 0.132
    roi_87: float = 0.086
    roi_201: float = 0.03

    # --- Time-based exit ---
    time_exit_bars: int = 24
    time_exit_profit: float = -0.01

    # --- Custom SL tighten ---
    custom_sl_bars: int = 5
    custom_sl_profit: float = 0.001
    custom_sl_value: float = 0.005

    # --- Health filters ---
    min_quote_vol_24h: float = 200_000.0
    max_atr_pct: float = 0.10
    max_candle_range_pct: float = 0.12

    # --- SLGate / shared gate configs ---
    g1_enabled: bool = False
    btc_sma_bars: int = 4800
    g9_enabled: bool = False
    min_daily_notional_usdt: float = 1_000_000.0
    rc1_enabled: bool = False
    min_history_months: int = 6
    g2_enabled: bool = False
    g9_liq_enabled: bool = False
    reg_v11_enabled: bool = False
    g7_volume_sort: bool = False
    g2_ho_enabled: bool = False
    s13_enabled: bool = False
    s14_enabled: bool = False
    vscore_enabled: bool = False
    gamma_enabled: bool = False
    vscore_lookback_bars: int = 30
    vscore_bars_per_year: int = 17_520
    vscore_score_floor: float = 0.5

    # --- G-VWAP regime gates (A1.T5 / AUD-036 uniformity backfill) ---
    # Unwired in S5 until calibrated for the 30m universe; defaults mirror
    # S4's 5m settings to keep the dataclass menu uniform.
    gvwap_macro_enabled: bool = False
    gvwap_dev_enabled: bool = False
    gvwap_width_enabled: bool = False
    vwap_roll_bars: int = 288
    vwap_dev_min_sigma: float = 0.35
    vwap_width_min_pct: float = 0.005
    vwap_macro_declining_sessions: int = 3

    # --- Port-time runtime / observability ---
    daily_kill_threshold: float = 0.08
    hard_floor_pct: float = 0.12
    position_id_prefix: str = "S5-E5HO30-"
    nui_db_path: str = ""
    nui_strategy_id: str = "s5_elliotv5ho_30m_binance_nt"
    nui_mode: str = "live"
    paper_mode: bool = False    # set True to suppress live order routing

    # --- Phase 3a PG-1: SDK bootstrap fields (SLBT plan §5.1/§5.2) ---
    # `pg_dsn` and `pg_marketdata_dsn` get the real values from compose
    # secrets at container startup (POSTGRES_DSN_FILE / PG_MARKETDATA_DSN_FILE);
    # the empty defaults keep unit tests and backtests constructable
    # without secrets injection. `db_path` (SQLite warmup) remains for one
    # release window — deprecated by PG-2's `pg_cold_start_preload`.
    pg_dsn: str = ""
    pg_marketdata_dsn: str = ""
    nui_display_name: str = "S5 ElliotV5HO 30m"
    nui_version: str = "1.0.0"
    # AUD-035 fleet remediation 2026-05-22: run.py:666-672 unconditionally
    # injects these from the YAML's `nui:` block; declare them so
    # forbid_unknown_fields=True doesn't crash boot.
    nui_heartbeat_interval_m: int = 3
    nui_upnl_stream_interval_ms: int = 5000
    nui_upnl_stream_enabled: bool = True
    heartbeat_interval_secs: int = 180     # Phase 1.6 contract: 0 falls back to 180

    # --- Phase 3a PG-6: HI-5 BNB-burn preflight + commission-currency
    # contract (SLBT plan §5.1 / STRATEGY_DEVELOPMENT_GUIDE §7.1). The
    # default settlement is USDT (Binance USDT-M perps). allow_bnb_discount
    # opts the operator into the BNB-burn fee discount AFTER acknowledging
    # the NT-core realized_pnl consequence — by default the preflight
    # fails fast on enrollment.
    allow_bnb_discount: bool = False
    settlement_currency: str = "USDT"


@dataclass
class S5EntryMetadata:
    """Per-position state for SL-11.

    NT Position already tracks instrument_id, avg_px_open, qty, ts_opened.
    This stores only what NT does NOT: the entry tag (which entry signal
    triggered) and the peak price (for the trailing-stop computation), plus
    the entry bar count for ROI/time/custom-SL elapsed-bars calculations.

    Phase 3b additions (L2 fill_handlers REQUIRES these as direct attrs,
    not getattr-with-default) — see STRATEGY_DEVELOPMENT_GUIDE.md §2:
      - direction       — read by ``_resolve_close_pnl`` at fill_handlers
                          .py:79; SL-11 is long-only futures, default
                          ``"long"``
      - entry_price     — read by ``_resolve_close_pnl`` at fill_handlers
                          .py:88/100 and ``handle_exit_fill`` at line 248
                          for pnl_pct fallback
      - entry_time_ns   — read by ``handle_exit_fill`` at line 237
                          (``getattr(meta, "entry_time_ns", 0) or
                          event.ts_event``); strategy-stamped at
                          register-pending time is more accurate than
                          inferring from event.ts_event at fill time.
    """

    entry_tag: str = ""
    peak_price: float = 0.0
    size_usdt: float = 0.0
    entry_bar_count: int = 0
    # Phase 3b L2-required fields (direct attrs, no getattr default in L2)
    direction: str = "long"
    entry_price: float = 0.0
    entry_time_ns: int = 0
    # P7-E (2026-06-05): canonical symbol of the position. Needed by
    # _on_entry_rejected to identify which _states[canon] to reset on
    # entry rejection. Backward-compat default "" so deserialised pre-
    # P7-E rows are still readable; the hook checks `if not canon` and
    # silently skips on empty.
    canon: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "S5EntryMetadata":
        return cls(
            entry_tag=str(d.get("entry_tag", "")),
            peak_price=float(d.get("peak_price", 0.0)),
            size_usdt=float(d.get("size_usdt", 0.0)),
            entry_bar_count=int(d.get("entry_bar_count", 0)),
            # Phase 3b new fields with back-compat defaults: pre-Phase-3b
            # on_save state dicts will lack these keys; .get(...) returns
            # the dataclass default ("long"/0.0/0) so legacy restore works.
            direction=str(d.get("direction", "long")),
            entry_price=float(d.get("entry_price", 0.0)),
            entry_time_ns=int(d.get("entry_time_ns", 0)),
            canon=str(d.get("canon", "")),
        )
