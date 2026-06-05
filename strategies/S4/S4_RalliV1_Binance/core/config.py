"""Config + entry metadata for SL-08 RalliV1 (slot S4)."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from nautilus_trader.config import StrategyConfig


class RalliV1_NTConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    """SL-08 strategy configuration.

    Defaults match SLBT RalliV1_NT.py:100-152 verbatim. Port-time additions
    (daily_kill_threshold, hard_floor_pct, position_id_prefix, paper_mode)
    follow the SL-11 pattern.
    """

    # --- Universe / venue / runtime ---
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"
    db_path: str = ""
    preload_end_ts_ns: int = 0
    initial_equity: float = 1_000.0     # placeholder; user fills at Gate 3
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005

    # --- 5m signal params (SLBT verbatim) ---
    startup_bars: int = 200
    base_nb_candles_buy: int = 14
    base_nb_candles_sell: int = 24
    low_offset: float = 0.975
    low_offset_2: float = 0.955
    high_offset: float = 0.991
    high_offset_2: float = 0.997
    ewo_high: float = 2.327
    ewo_high_2: float = -2.327
    ewo_low: float = -20.988
    rsi_buy: int = 60        # Group B threshold
    rsi_buy_2: int = 45      # Group A threshold
    stoploss: float = 0.30

    # --- ROI table (FIX-SL08-A, SLBT lines 326-346) ---
    roi_0: float = 0.04
    roi_40: float = 0.032
    roi_87: float = 0.018
    roi_201: float = 0.0

    # --- Custom-SL tighten (FIX-SL08-B, SLBT lines 309-313) ---
    custom_sl_bars: int = 28           # 140min / 5min
    custom_sl_profit: float = 0.001
    custom_sl_value: float = 0.005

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

    # --- G-VWAP regime gates (2026-05-10 W3 bear-grind fix) ---
    gvwap_macro_enabled: bool = False
    gvwap_dev_enabled: bool = False
    gvwap_width_enabled: bool = False
    vwap_roll_bars: int = 288               # 288 = 1 day of 5m bars
    vwap_dev_min_sigma: float = 0.35
    vwap_width_min_pct: float = 0.005
    vwap_macro_declining_sessions: int = 3

    # --- Port-time runtime / observability ---
    daily_kill_threshold: float = 0.08
    hard_floor_pct: float = 0.12
    position_id_prefix: str = "S4-RALLI-"
    nui_db_path: str = ""
    nui_strategy_id: str = "s4_ralli_v1_binance_nt"
    nui_mode: str = "live"
    paper_mode: bool = False

    # --- Phase 3c PG-1: SDK bootstrap fields (SLBT plan §5.1) ---
    # `pg_dsn` and `pg_marketdata_dsn` get the real values from compose
    # secrets at container startup; empty defaults keep unit tests and
    # backtests constructable without secrets injection.
    pg_dsn: str = ""
    pg_marketdata_dsn: str = ""
    nui_display_name: str = "S4 RalliV1"
    nui_version: str = "1.0.0"
    # AUD-035 fleet remediation 2026-05-22: run.py:666-672 unconditionally
    # injects these from the YAML's `nui:` block; declare them so
    # forbid_unknown_fields=True doesn't crash boot.
    nui_heartbeat_interval_m: int = 3
    nui_upnl_stream_interval_ms: int = 5000
    nui_upnl_stream_enabled: bool = True
    heartbeat_interval_secs: int = 180     # Phase 1.6 contract: 0 falls back to 180

    # --- Phase 3c PG-6: HI-5 BNB-burn preflight + commission-currency ---
    allow_bnb_discount: bool = False
    settlement_currency: str = "USDT"

    # --- Phase 3c PG-10: risk-state persistence across container restarts ---
    # When True, load_peak() rehydrates the daily-kill baseline on on_start so
    # a mid-day restart measures drawdown from the correct pre-restart equity.
    risk_state_persistence_enabled: bool = False


@dataclass
class S4EntryMetadata:
    """Per-position state for SL-08.

    NT Position already tracks instrument_id, avg_px_open, qty, ts_opened.
    `entry_tag` records which of A1/A2/A3/B1/B2/B3 fired so post-mortem
    can attribute returns by sub-signal.
    """

    entry_tag: str = ""
    entry_price: float = 0.0
    size_usdt: float = 0.0
    entry_bar_count: int = 0
    # Phase 3b L2-required fields (direct attrs, no getattr default in L2)
    direction: str = "long"
    entry_time_ns: int = 0
    # P7-E (2026-06-05): canonical symbol of the position. Needed by
    # _on_entry_rejected to identify which _states[canon] to reset
    # on entry rejection. Backward-compat default "" so deserialised
    # pre-P7-E rows are still readable; the hook checks `if not canon`
    # and silently skips on empty.
    canon: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "S4EntryMetadata":
        return cls(
            entry_tag=str(d.get("entry_tag", "")),
            entry_price=float(d.get("entry_price", 0.0)),
            size_usdt=float(d.get("size_usdt", 0.0)),
            entry_bar_count=int(d.get("entry_bar_count", 0)),
            # Phase 3b new fields with back-compat defaults
            direction=str(d.get("direction", "long")),
            entry_time_ns=int(d.get("entry_time_ns", 0)),
            canon=str(d.get("canon", "")),
        )
