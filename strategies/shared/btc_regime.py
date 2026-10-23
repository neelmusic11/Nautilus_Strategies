"""Pure BTC 6-hour regime classification shared by strategy modules."""

from __future__ import annotations

import logging

import pandas as pd


ATR_WINDOW = 14  # k periods for Wilder ATR
REGIME_SMA_BARS = 200  # BTC SMA trend window (200 x 6H = 50 days)
REGIME_ATR_BARS = 168  # ATR percentile rank window (168 x 6H = 42 days)
REGIME_VOL_THRESHOLD = 0.40  # ATR rank below this pct -> "stable" volatility
REGIME_D_SHORT_MULT = 0.50  # State D: shorts run at half size (regime_dhybrid rule)

_REGIME_MIN_BARS = REGIME_SMA_BARS + ATR_WINDOW + 5


def compute_atr(df: pd.DataFrame, window: int = ATR_WINDOW) -> pd.Series:
    """ATR over k periods -- Wilder's smoothing (alpha = 1/k)."""
    h, l, c = df["high"], df["low"], df["close"]
    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / window, adjust=False).mean()


def compute_regime_state(
    btc_df: pd.DataFrame,
    *,
    logger: logging.Logger,
) -> tuple[str, float, float]:
    """
    4-state BTC regime classifier (V11, regime_dhybrid).
    Returns: (state_label, long_multiplier, short_multiplier).
    """
    n_bars = len(btc_df)

    if n_bars < _REGIME_MIN_BARS:
        logger.warning(
            f"[REGIME] Insufficient BTC history: {n_bars} bars < {_REGIME_MIN_BARS} required. "
            f"Defaulting to State A."
        )
        return "A", 1.0, 1.0

    logger.info(f"[REGIME] Computing from {n_bars} BTC bars ...")

    closes = btc_df["close"]
    close = float(closes.iloc[-1])

    sma200 = float(closes.rolling(REGIME_SMA_BARS).mean().iloc[-1])
    trend_up = close > sma200
    gap_pct = (close - sma200) / sma200 * 100

    logger.info(
        f"[REGIME] Trend signal: BTC={close:.0f}  SMA200={sma200:.0f}  "
        f"gap={gap_pct:+.2f}%  -> {'BULL (above SMA)' if trend_up else 'BEAR (below SMA)'}"
    )

    atr_s = compute_atr(btc_df[["high", "low", "close"]], ATR_WINDOW)
    atr_tail = atr_s.dropna().tail(REGIME_ATR_BARS)

    if len(atr_tail) < 20:
        logger.warning(f"[REGIME] Insufficient ATR history: {len(atr_tail)} bars. Defaulting to A.")
        return "A", 1.0, 1.0

    cur_atr = float(atr_tail.iloc[-1])
    atr_rank = float((atr_tail < cur_atr).mean())
    vol_low = atr_rank < REGIME_VOL_THRESHOLD
    atr_mean = float(atr_tail.mean())

    logger.info(
        f"[REGIME] Vol signal:   ATR={cur_atr:.4f}  "
        f"ATR_mean(42d)={atr_mean:.4f}  "
        f"ATR_rank={atr_rank:.2f} (vs {REGIME_VOL_THRESHOLD:.2f})  "
        f"-> {'STABLE (low vol)' if vol_low else 'CHAOTIC (high vol)'}"
    )

    state = {
        (True, True): "A",
        (True, False): "B",
        (False, True): "C",
        (False, False): "D",
    }[(trend_up, vol_low)]

    l_mult, s_mult = {
        "A": (1.00, 1.00),
        "B": (0.70, 0.70),
        "C": (0.50, 1.00),
        "D": (0.00, REGIME_D_SHORT_MULT),
    }[state]

    state_descriptions = {
        "A": "Bull + Stable   -> FULL SIZE",
        "B": "Bull + Chaotic  -> REDUCED SIZE",
        "C": "Bear + Stable   -> PROTECT LONGS / FULL SHORTS",
        "D": "Bear + Chaotic  -> NO NEW LONGS / CAUTIOUS SHORTS",
    }
    logger.info(
        f"[REGIME] == STATE {state}: {state_descriptions[state]} ==  "
        f"long x{l_mult:.2f}  short x{s_mult:.2f}"
    )

    if state == "D":
        logger.info(
            f"[REGIME] State D -- all new LONG entries BLOCKED.  "
            f"SHORT entries at {s_mult:.0%} weight (regime_dhybrid)."
        )
    elif state == "C":
        logger.info(
            f"[REGIME] State C -- LONG entries at {l_mult:.0%}.  SHORT entries at 100%."
        )
    elif state == "B":
        logger.info(f"[REGIME] State B -- both legs at {l_mult:.0%} weight.")

    return state, l_mult, s_mult
