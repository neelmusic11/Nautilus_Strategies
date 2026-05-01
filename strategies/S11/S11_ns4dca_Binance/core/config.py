# ruff: noqa: ERA001
# G10 — ERA001 waived: the `# Formula: ((max_rate - open_rate) / 100) > ...`
# line documents the literal Freqtrade V9 trail-exit formula (divisor=100 is
# an intentional upstream quirk that biases toward high-priced assets). This
# is reference-spec documentation, not commented-out code.
"""
core/config.py — All strategy constants for newstrategy4dca VBT port.

No Freqtrade types. Pure Python / numpy-compatible constants.
All hyperopt params are the V9 production-optimised values.
"""

# ---------------------------------------------------------------------------
# Timerange & IS/OOS boundaries
# ---------------------------------------------------------------------------
# Indicator warmup: largest window is r_480_1h (480 1h bars = 20 days).
# Data loader preloads this many days before the window start so indicators
# are fully primed at bar 0 of the trading period.
WARMUP_DAYS = 20

DATA_START      = "2020-01-01"
DATA_END        = "2026-12-31"       # open-ended; actual end = available data

IS_START        = "2020-01-01"
IS_END          = "2022-12-31"

OOS_START       = "2023-01-01"
OOS_END         = "2026-12-31"

# Walk-forward schedule
WF_TRAIN_MONTHS = 18
WF_TEST_MONTHS  = 6
WF_STEP_MONTHS  = 6

# ---------------------------------------------------------------------------
# Timeframes
# ---------------------------------------------------------------------------
TF_BASE    = "5m"      # primary bar timeframe
TF_HIGHER  = "1h"      # secondary timeframe for HTF indicators
BARS_PER_HOUR = 12     # 60 / 5

# ---------------------------------------------------------------------------
# Universe (155 pairs — V10 frozen list)
# ---------------------------------------------------------------------------
UNIVERSE = [
    "1INCH/USDT", "AAVE/USDT", "ACH/USDT", "ADA/USDT", "ALGO/USDT",
    "AMP/USDT", "API3/USDT", "APT/USDT", "AR/USDT", "ARB/USDT",
    "ARKM/USDT", "ASTR/USDT", "AUDIO/USDT", "AVAX/USDT", "AXL/USDT",
    "AXS/USDT", "BABY/USDT", "BAND/USDT", "BAT/USDT", "BCH/USDT",
    "BLUR/USDT", "BONK/USDT", "C98/USDT", "CAKE/USDT", "CELO/USDT",
    "CHZ/USDT", "COMP/USDT", "COW/USDT", "CRV/USDT", "CTK/USDT",
    "DASH/USDT", "DCR/USDT", "DGB/USDT", "DOGE/USDT", "DOT/USDT",
    "DUSK/USDT", "DYDX/USDT", "EGLD/USDT", "EIGEN/USDT", "ENA/USDT",
    "ENS/USDT", "ETC/USDT", "ETH/USDT", "FET/USDT", "FIL/USDT",
    "FLOKI/USDT", "FLOW/USDT", "GALA/USDT", "GMT/USDT", "GRT/USDT",
    "HBAR/USDT", "HOT/USDT", "HUMA/USDT", "ICP/USDT", "ICX/USDT",
    "IMX/USDT", "INJ/USDT", "IOTA/USDT", "IOTX/USDT", "JASMY/USDT",
    "JTO/USDT", "JUP/USDT", "KAITO/USDT", "KSM/USDT", "LA/USDT",
    "LDO/USDT", "LINK/USDT", "LPT/USDT", "LRC/USDT", "LSK/USDT",
    "LTC/USDT", "LUNA/USDT", "LUNC/USDT", "MANA/USDT", "ME/USDT",
    "MEME/USDT", "MINA/USDT", "NEAR/USDT", "NEO/USDT", "NEXO/USDT",
    "ONDO/USDT", "ONE/USDT", "ONT/USDT", "OP/USDT", "PENDLE/USDT",
    "PENGU/USDT", "PEPE/USDT", "PHA/USDT", "POL/USDT", "PYTH/USDT",
    "QNT/USDT", "QTUM/USDT", "RAY/USDT", "RED/USDT", "RENDER/USDT",
    "REQ/USDT", "REZ/USDT", "RIF/USDT", "RLC/USDT", "ROSE/USDT",
    "RPL/USDT", "RSR/USDT", "S/USDT", "SAHARA/USDT", "SAND/USDT",
    "SEI/USDT", "SFP/USDT", "SHIB/USDT", "SKL/USDT", "SNX/USDT",
    "SOL/USDT", "SPELL/USDT", "SPK/USDT", "SSV/USDT", "STG/USDT",
    "STRAX/USDT", "STRK/USDT", "STX/USDT", "SUI/USDT", "SUN/USDT",
    "SUPER/USDT", "SUSHI/USDT", "SXP/USDT", "T/USDT", "TAO/USDT",
    "TFUEL/USDT", "THETA/USDT", "TIA/USDT", "TON/USDT", "TRUMP/USDT",
    "TRX/USDT", "TURBO/USDT", "TWT/USDT", "UMA/USDT", "UNI/USDT",
    "USTC/USDT", "VET/USDT", "VTHO/USDT", "WAXP/USDT", "WIF/USDT",
    "WLD/USDT", "WOO/USDT", "XEC/USDT", "XLM/USDT", "XRP/USDT",
    "XTZ/USDT", "XVG/USDT", "XVS/USDT", "YFI/USDT", "ZEC/USDT",
    "ZEN/USDT", "ZIL/USDT", "ZK/USDT", "ZRO/USDT", "ZRX/USDT",
]

# Dynamic universe: minimum average daily notional volume (USDT) to be
# included in a walk-forward window.  Applied per-window at WF window start.
MIN_DAILY_NOTIONAL_USDT = 1_000_000.0   # $1M/day

# Pairs permanently excluded from backtest universe due to catastrophic price
# collapses that produce degenerate simulation results (near-zero close prices
# cause astronomical profit ratios in the Numba loop).
# LUNA: Terra collapse May 2022, $119 → $0.00005.
# LUNC: post-collapse residual token, perpetually near-zero.
# USTC: Terra USD depegging event, same window.
UNIVERSE_BLACKLIST = frozenset([
    "LUNA/USDT",   # Terra collapse May 2022
    "LUNC/USDT",   # Post-collapse residual (formerly LUNA)
    "USTC/USDT",   # Terra USD depeg
])

# ---------------------------------------------------------------------------
# Data paths (Freqtrade feather format, Binance spot 5m)
# ---------------------------------------------------------------------------
import os

FEATHER_BASE_DIR = os.path.expanduser(
    "~/freqtrade/user_data/data/binance"
)
# Pattern: {FEATHER_BASE_DIR}/{symbol_safe}_{TF_BASE}.feather
# Where symbol_safe = pair.replace("/", "_")  e.g. "BTC_USDT_5m.feather"

# ---------------------------------------------------------------------------
# Exchange / fees
# ---------------------------------------------------------------------------
MAKER_FEE = 0.001       # 0.10% — Binance spot BNB-fee tier
TAKER_FEE = 0.001
FEE_RT    = MAKER_FEE + TAKER_FEE   # round-trip fee (entry + exit)

# ---------------------------------------------------------------------------
# Position sizing
# ---------------------------------------------------------------------------
STAKE_AMOUNT       = 100.0   # USDT per entry (V10 dry-run FS100)
INITIAL_EQUITY     = 5000.0  # V10 dry-run wallet
MIN_NOTIONAL_USDT  = 10.0    # Binance spot min notional — dust below this is abandoned on reconcile

# Stoploss floor (hard, replaces Freqtrade stoploss = -0.99 in V9)
STOPLOSS_FLOOR = -0.12   # -12% from entry (V10 change)

# ---------------------------------------------------------------------------
# Indicator periods (buy_params / sell_params from V9 hyperopt)
# ---------------------------------------------------------------------------
BUY_PARAMS = dict(
    bbdelta_close            = 0.01568,
    bbdelta_tail             = 0.75301,
    close_bblower            = 0.01195,
    closedelta_close         = 0.0092,
    base_nb_candles_buy      = 12,
    low_offset               = 0.985,
    rocr_1h                  = 0.57032,
    rocr1_1h                 = 0.7210406300824859,
    # Clucha signal
    buy_clucha_bbdelta_close  = 0.049,
    buy_clucha_bbdelta_tail   = 1.146,
    buy_clucha_close_bblower  = 0.018,
    buy_clucha_closedelta_close = 0.017,
    buy_clucha_rocr_1h        = 0.526,
    # V2 / BB-based signals
    buy_bb_width_1h           = 1.074,
    buy_bb_width              = 0.095,
    buy_bb_delta              = 0.025,
    buy_roc_1h                = 10,
    buy_closedelta            = 15.0,
    buy_bb_factor             = 0.995,
    # RMI / SRSI signal
    buy_cci                   = -116,
    buy_cci_length            = 25,
    buy_rmi                   = 49,
    buy_rmi_length            = 17,
    buy_srsi_fk               = 32,
)

SELL_PARAMS = dict(
    pHSL                     = -0.397,   # BB_RPB_TSL hard stop (NOT used in V9)
    pPF_1                    = 0.012,
    pPF_2                    = 0.070,
    pSL_1                    = 0.015,
    pSL_2                    = 0.068,
    sell_bbmiddle_close      = 1.0909210168690215,
    sell_fisher              = 0.46405736994786184,
    base_nb_candles_sell     = 22,
    high_offset              = 1.014,
    high_offset_2            = 1.010,
    sell_deadfish_profit     = -0.063,
    sell_deadfish_bb_factor  = 0.954,
    sell_deadfish_bb_width   = 0.043,
    sell_deadfish_volume_factor = 2.37,
)

# ---------------------------------------------------------------------------
# NFI signal constants (buy_44, buy_37, buy_7)
# ---------------------------------------------------------------------------
NFI_PARAMS = dict(
    buy_44_ma_offset   = 0.982,
    buy_44_ewo         = -18.143,
    buy_44_cti         = -0.8,
    buy_44_r_1h        = -75.0,
    buy_37_ma_offset   = 0.98,
    buy_37_ewo         =  9.8,
    buy_37_rsi         = 56.0,
    buy_37_cti         = -0.7,
    buy_ema_open_mult_7 = 0.030,
    buy_cti_7          = -0.89,
)

# ---------------------------------------------------------------------------
# V10 signal constants (Break / Local-Uptrend / VWAP-PD)
# ---------------------------------------------------------------------------
SIGNAL_PARAMS = dict(
    # Break signal (relaxed thresholds for DCA eligibility)
    BUY_BREAK_BB_WIDTH_1H_RELAXED       = 1.30,
    BUY_BREAK_BB_FACTOR_RELAXED         = 0.999,
    # Local uptrend signal (relaxed)
    BUY_LOCAL_UPTREND_EMA_DIFF_RELAXED  = 0.022,
    BUY_LOCAL_UPTREND_BB_FACTOR_RELAXED = 0.999,
    # VWAP pump-detect gate
    VWAP_EMA200_SLOPE_BARS              = 288,    # 1 day at 5m
    VWAP_PD_ROLLING_HIGH_BARS           = 576,    # 2 days at 5m
    VWAP_PD_MAX_DROP_RATIO              = 0.65,
    VWAP_PD_TCP4_MAX                    = 0.25,
)

# ---------------------------------------------------------------------------
# DCA (position adjustment) parameters
# ---------------------------------------------------------------------------
DCA_ELIGIBLE_TAGS = frozenset(["break_signal", "local_uptrend"])

DCA_CTL = dict(
    enabled  = False,           # CTL = no DCA
)

DCA_FR2 = dict(
    enabled      = True,
    so1_trigger  = -0.045,      # -4.5% from open rate → place SO1
    so2_trigger  = -0.085,      # -8.5% from open rate → place SO2
    so1_scale    = 0.60,        # SO1 = 60% of initial stake
    so2_scale    = 0.40,        # SO2 = 40% of initial stake
    max_orders   = 2,           # max safety orders per trade
)

DCA_BR2 = dict(
    enabled      = True,
    so1_trigger  = -0.045,
    so2_trigger  = -0.085,
    so1_scale    = 0.40,        # SO1 = 40% of initial stake (back-loaded)
    so2_scale    = 0.60,        # SO2 = 60% of initial stake
    max_orders   = 2,
)

# ---------------------------------------------------------------------------
# Trail-exit parameters (custom_exit trail_target_1/2 in V9)
# trail_target_2 fires ~35/experiment; trail_target_1 fires 0-2
# Formula: ((max_rate - open_rate) / 100) > (current_profit + trail_down)
# NOTE: divisor is literal 100, NOT open_rate — replicates Freqtrade quirk
# ---------------------------------------------------------------------------
TRAIL_PARAMS = dict(
    # trail_target_2 (primary — fires ~35/experiment)
    trail2_profit_min  = 0.04,     # position must have at least 4% profit
    trail2_profit_max  = 0.11,     # only applies below 11% profit
    trail2_down        = 0.015,    # 1.5% pullback from running max triggers
    # trail_target_1 (high-profit — fires 0-2/experiment)
    trail1_profit_min  = 0.10,     # position must have at least 10% profit
    trail1_profit_max  = 0.40,     # only applies below 40% profit
    trail1_down        = 0.03,     # 3.0% pullback from running max triggers
)

# ---------------------------------------------------------------------------
# Deadfish exit parameters (sell_deadfish_* from sell_params)
# ---------------------------------------------------------------------------
DEADFISH_PROFIT_THRESHOLD  = SELL_PARAMS["sell_deadfish_profit"]    # -0.063
DEADFISH_BB_FACTOR         = SELL_PARAMS["sell_deadfish_bb_factor"]  # 0.954
DEADFISH_BB_WIDTH          = SELL_PARAMS["sell_deadfish_bb_width"]   # 0.043
DEADFISH_VOLUME_FACTOR     = SELL_PARAMS["sell_deadfish_volume_factor"]  # 2.37

# ---------------------------------------------------------------------------
# Indicator window shorthands (derived from buy/sell params for convenience)
# ---------------------------------------------------------------------------
BB_WINDOW_BUY  = BUY_PARAMS["base_nb_candles_buy"]    # 12
BB_WINDOW_SELL = SELL_PARAMS["base_nb_candles_sell"]   # 22
RMI_LENGTH     = BUY_PARAMS["buy_rmi_length"]          # 17
CCI_LENGTH     = BUY_PARAMS["buy_cci_length"]          # 25

# ---------------------------------------------------------------------------
# V10 liquidity gate (confirm_trade_entry) — replicated in VBT pre-filter
# ---------------------------------------------------------------------------
LIQUIDITY_LOOKBACK_BARS = 5     # candles (5m bars)
LIQUIDITY_MULTIPLE_CTL  = 10.0  # 10× worst-case stake for CTL
LIQUIDITY_MULTIPLE_DCA  = 20.0  # 20× worst-case stake for DCA (includes SO1+SO2)

# ---------------------------------------------------------------------------
# Backtest engine modes
# ---------------------------------------------------------------------------
class Mode:
    CTL = "CTL"    # fixed stake, no DCA
    FR2 = "FR2"    # front-loaded DCA
    BR2 = "BR2"    # back-loaded DCA

DCA_CONFIG = {
    Mode.CTL: DCA_CTL,
    Mode.FR2: DCA_FR2,
    Mode.BR2: DCA_BR2,
}
