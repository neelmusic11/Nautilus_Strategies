"""
upnl_preflight.py — Fail-fast check for UPL-1 live mark-price wiring.

UPL-1 is the push-driven unrealized P&L stream: strategies must subscribe to
mark prices (futures) or quote ticks (spot) so that `UPNL_TICK` envelopes
carry fresh marks. A strategy with `nui.upnl_stream_enabled=true` but no
subscription call sites would silently fall back to stale data — which is the
exact bug UPL-1 removed. This preflight scans the strategy's source file at
runner boot and blocks startup when the wiring is missing.

Usage (from run.py, after config load, before TradingNode build)::

    from strategies.shared.upnl_preflight import assert_upnl_wiring

    assert_upnl_wiring(
        strategy_file=resolve_strategy_file(cfg, strategy_dir),
        enabled=bool(cfg.get("nui", {}).get("upnl_stream_enabled", True)),
    )

The check is static (AST-free regex on the .py source) because it must run
before the strategy class is instantiated — no access to `self.subscribe_*`
call trace at that point. That is strong enough to catch the drop-outs this
guard exists to prevent: a file that never names either subscription API.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

# Match either subscribe_mark_prices(...) or subscribe_quote_ticks(...) as a
# method call. `\b` anchors prevent false matches on similarly-named symbols
# (e.g. subscribe_mark_prices_stream_disabled in a comment).
_SUBSCRIBE_PATTERN = re.compile(
    r"\b(subscribe_mark_prices|subscribe_quote_ticks)\s*\(",
)


class UpnlWiringError(RuntimeError):
    """Raised when UPL-1 is enabled but the strategy source lacks subs."""


def assert_upnl_wiring(strategy_file: str | Path, *, enabled: bool) -> None:
    """Fail-fast guard for UPL-1 subscription presence.

    Parameters
    ----------
    strategy_file : str | Path
        Absolute path to the strategy `.py` file loaded by the runner.
    enabled : bool
        Effective value of `nui.upnl_stream_enabled` (default True).

    Raises
    ------
    UpnlWiringError
        If `enabled` is True and the source file contains no
        `subscribe_mark_prices(` or `subscribe_quote_ticks(` call sites.
    FileNotFoundError
        If `strategy_file` cannot be read — the runner should not proceed
        with an unresolved strategy path.
    """
    if not enabled:
        log.info("[UPL-1 preflight] skipped: upnl_stream_enabled=false")
        return

    path = Path(strategy_file)
    source = path.read_text(encoding="utf-8")
    matches = _SUBSCRIBE_PATTERN.findall(source)
    if not matches:
        raise UpnlWiringError(
            f"UPL-1 preflight failed: nui.upnl_stream_enabled=true but "
            f"{path.name} contains zero subscribe_mark_prices() or "
            f"subscribe_quote_ticks() call sites. Without live marks the "
            f"UPNL_TICK stream would backfill to stale data. Wire the "
            f"subscriptions (see template/MyStrategy_NT.py UPL-1 guide) or "
            f"set upnl_stream_enabled=false to opt out explicitly."
        )

    log.info(
        "[UPL-1 preflight] ok: %s has %d subscription call site(s) (%s)",
        path.name,
        len(matches),
        ", ".join(sorted(set(matches))),
    )


def resolve_strategy_file(cfg: dict, strategy_dir: str | Path) -> Path:
    """Resolve the .py file backing ``cfg['strategy_path']``.

    `strategy_path` is formatted `"ModuleName:StrategyClass"`; the runner
    adds `strategy_dir` to `sys.path` so `ModuleName.py` lives there.
    """
    raw = str(cfg.get("strategy_path", "") or "")
    module_name = raw.split(":", 1)[0].strip()
    if not module_name:
        raise ValueError("cfg['strategy_path'] missing or empty")
    # Support dotted module paths by taking the last segment as the filename.
    leaf = module_name.rsplit(".", 1)[-1]
    candidate = Path(strategy_dir) / f"{leaf}.py"
    if not candidate.exists():
        raise FileNotFoundError(
            f"Strategy file not found for strategy_path={raw!r}: {candidate}"
        )
    return candidate
