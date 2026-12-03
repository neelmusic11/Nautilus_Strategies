"""Phase 15 M-CL3 3i — FLEET ADMISSION GATE (CI-blocking).

Proves the command-lifecycle contract holds for EVERY runnable strategy, derived
from LIVE LAUNCH CONFIG — never a filename grep (dev_plan/15 §6b/§6d). A new
runnable strategy that forgets the installer, or any strategy that re-introduces
the dead SDK-daemon force_exit path, fails CI here.

Authoritative runnable set (the SAME chain run.py + the fleet launcher use):
  NT-V3 strategies.d/*.yml (active overlays — .shelved/.disabled/.example are off
  the `*.yml` glob, exactly fleet-restart.sh:205)
    → each overlay's `command: python run.py --config /app/strategies/<…>.yaml`
    → that strategy config.yaml's `strategy_path: "Module:Class"`
    → the Module.py file beside the config.

Per §6d this gate must PROVE the set or STOP — so it FAILS (never silently skips)
if it cannot locate the NT-V3 fleet config. NT-V3 must sit beside
Nautilus_Strategies (or set NTV3_DIR), the mirror of the NT-V3 real-PG projection
gate which reads the NS sibling.
"""
from __future__ import annotations

import ast
import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest
import yaml


def _called_names(src: str) -> set:
    """Set of function names CALLED anywhere in the module (AST, so a commented-out
    or docstring/string mention does NOT count — F1: the gate must catch a dropped
    installer, not a leftover token)."""
    names: set = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name):
                names.add(f.id)
            elif isinstance(f, ast.Attribute):
                names.add(f.attr)
    return names


def _calls_set_command_callback_force_exit(src: str) -> bool:
    """True iff there is a real `*.set_command_callback("force_exit", …)` CALL
    (AST — ignores comments/docstrings/frozen-variant string mentions)."""
    for node in ast.walk(ast.parse(src)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "set_command_callback" and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "force_exit"):
            return True
    return False

NS_ROOT = Path(__file__).resolve().parents[1]  # …/Nautilus_Strategies
RUNNER_PATH = NS_ROOT / "strategies" / "run.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("nt_v3_runner_module_for_fleet_gate", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _find_ntv3() -> Path | None:
    cands = []
    env = os.environ.get("NTV3_DIR")
    if env:
        cands.append(Path(env))
    cands += [NS_ROOT.parent / "NT-V3", NS_ROOT.parent / "ntv3"]
    for c in cands:
        if (c / "strategies.d").is_dir():
            return c
    return None


NTV3 = _find_ntv3()


def _require_ntv3() -> Path:
    if NTV3 is None:
        pytest.fail(
            "FLEET GATE cannot prove the runnable set: no NT-V3/strategies.d found "
            "beside Nautilus_Strategies (set NTV3_DIR). Per dev_plan/15 §6d the gate "
            "must STOP AND REPORT rather than silently pass."
        )
    return NTV3


_CONFIG_RE = re.compile(r"--config\s+(\S+)")
_STRATEGY_PATH_RE = re.compile(r"""strategy_path\s*:\s*["']?([^"'\n]+?)["']?\s*$""", re.M)


def _runnable() -> list[tuple[str, Path, Path, str]]:
    """Return (overlay_name, config_path, module_file, class_name) per runnable
    strategy, resolved from the live launch command (NOT filenames)."""
    ntv3 = _require_ntv3()
    out: list[tuple[str, Path, Path, str]] = []
    overlays = sorted((ntv3 / "strategies.d").glob("*.yml"))
    assert overlays, f"no active overlays in {ntv3/'strategies.d'} (*.yml glob empty)"
    for overlay in overlays:
        text = overlay.read_text(encoding="utf-8")
        m = _CONFIG_RE.search(text)
        assert m, f"overlay {overlay.name}: no `--config <path>` in its command"
        cfg_path = m.group(1)
        assert cfg_path.startswith("/app/strategies/"), (
            f"overlay {overlay.name}: unexpected config path {cfg_path!r} "
            f"(expected /app/strategies/… so it maps to the NS strategies dir)"
        )
        ns_cfg = NS_ROOT / "strategies" / cfg_path[len("/app/strategies/"):]
        assert ns_cfg.is_file(), f"overlay {overlay.name}: config {ns_cfg} not found"
        sp = _STRATEGY_PATH_RE.search(ns_cfg.read_text(encoding="utf-8"))
        assert sp, f"{ns_cfg}: no strategy_path"
        module, _, cls = sp.group(1).partition(":")
        module_file = ns_cfg.parent / f"{module}.py"
        assert module_file.is_file(), (
            f"overlay {overlay.name}: strategy module {module_file} not found"
        )
        out.append((overlay.name, ns_cfg, module_file, cls))
    return out


# ── the set is provable + non-empty ─────────────────────────────────────────

def test_fleet_gate_ast_helpers_ignore_comments_docstrings_strings():
    """F1 meta-test: the gate's AST helpers must NOT be fooled by a commented-out /
    docstring / string-literal token (the whole point of switching off substrings)."""
    fooled = (
        'def on_start(self):\n'
        '    """install_command_lifecycle(self) — in a docstring."""\n'
        '    # install_command_lifecycle(self)  commented out\n'
        '    x = "install_command_lifecycle("  # string literal\n'
    )
    assert "install_command_lifecycle" not in _called_names(fooled)
    real = "def on_start(self):\n    install_command_lifecycle(self)\n"
    assert "install_command_lifecycle" in _called_names(real)
    assert _calls_set_command_callback_force_exit('x.set_command_callback("force_exit", h)')
    assert not _calls_set_command_callback_force_exit('# x.set_command_callback("force_exit", h)')
    assert not _calls_set_command_callback_force_exit('y = "set_command_callback force_exit"')


def test_runnable_set_resolves_from_live_config():
    runnable = _runnable()
    assert len(runnable) >= 1
    # Surface the proven set for the record (visible in -v / on failure).
    names = sorted(f"{o}→{m.name}:{c}" for o, _cfg, m, c in runnable)
    assert all(":" in n for n in names), names


# ── every runnable strategy installs the lifecycle subscriber ────────────────

def test_every_runnable_strategy_installs_command_lifecycle():
    missing = []
    for overlay, _cfg, module_file, cls in _runnable():
        called = _called_names(module_file.read_text(encoding="utf-8"))
        # Either installs directly (inline group S6/S11) or via the shared
        # register_force_exit_callback (wiring group S2/S3/S4/S5/S8 — that helper
        # calls install_command_lifecycle). AST CALL, not a substring (F1).
        if not ({"install_command_lifecycle", "register_force_exit_callback"} & called):
            missing.append(f"{overlay} ({module_file.name}:{cls})")
    assert not missing, (
        "these runnable strategies do NOT install the command lifecycle (operator "
        "force_exit would never reach them) — see dev_plan/15 §6b: " + ", ".join(missing)
    )


# ── no runnable strategy rides the dead SDK-daemon force_exit path ───────────

def test_no_runnable_strategy_registers_daemon_force_exit():
    offenders = []
    for overlay, _cfg, module_file, _cls in _runnable():
        if _calls_set_command_callback_force_exit(module_file.read_text(encoding="utf-8")):
            offenders.append(f"{overlay} ({module_file.name})")
    assert not offenders, (
        "these runnable strategies still register force_exit on the dead SDK-daemon "
        "callback path (the daemon excludes force_exit from its claim, so it is dead) "
        "— must flow via the msgbus lifecycle (§6b/§6d): " + ", ".join(offenders)
    )


# ── the template carries the contract so future strategies inherit it ────────

def test_template_includes_lifecycle_installer():
    tmpl = NS_ROOT / "strategies" / "_template" / "MyStrategy_NT.py"
    assert tmpl.is_file(), f"strategy template not found at {tmpl}"
    assert "install_command_lifecycle" in _called_names(tmpl.read_text(encoding="utf-8")), (
        "the strategy template must install the command lifecycle so a new strategy "
        "cannot start without lifecycle wiring (§6b fleet gate)"
    )


# ── the SDK daemon default force_exit handler stays removed (H3) ─────────────

def test_sdk_daemon_force_exit_default_removed():
    ntv3 = _require_ntv3()
    client = ntv3 / "nui" / "sdk" / "client.py"
    if not client.is_file():
        pytest.fail(f"cannot verify SDK daemon force_exit removal: {client} missing")
    src = client.read_text(encoding="utf-8")
    assert "_default_force_exit" not in src, (
        "the SDK set_actor_ref still references _default_force_exit — the dead "
        "daemon force_exit default must stay removed so force_exit only flows via "
        "the msgbus lifecycle (§6b/§6d, audit H3)"
    )
    # The daemon claim must still EXCLUDE force_exit (bridge is sole claimer).
    assert "NOT IN ('recon_adopt', 'force_exit')" in src, (
        "SDK check_commands must keep excluding force_exit from its claim"
    )


# ── Phase E.5: NT StrategyId distinctness (commingling guard) ────────────────
# NautilusTrader builds StrategyId = f"{config.strategy_id or ClassName}-{tag}"
# (trading/strategy.pyx). When strategy_id is unset, the id == the Python class
# name, so two strategies sharing a base class name collide on ONE StrategyId,
# mis-attributing external_order_claims (the 2026 ElliotV5HO S5/S8 commingling,
# previously fixable only by a manual class rename). run.py now pins strategy_id =
# class name explicitly (zero migration), and this gate fails LOUD if the runnable
# fleet ever resolves two strategies to the same NT StrategyId component.

_YAML_STRATEGY_ID_RE = re.compile(r"(?m)^\s{2,}strategy_id:\s*['\"]?([A-Za-z0-9_-]+)")


def _effective_nt_component_id(ns_cfg: Path, class_name: str) -> str:
    """Mirror run.py: explicit ``strategy:strategy_id`` from the yaml if present,
    else the class name from strategy_path (what run.py pins it to)."""
    text = ns_cfg.read_text(encoding="utf-8")
    # An explicit NT strategy_id lives under the top-level ``strategy:`` block, not
    # under ``nui:`` (which is the bridge's nui_strategy_id, a different field).
    strat_block = text.split("\nnui:")[0]
    m = _YAML_STRATEGY_ID_RE.search(strat_block)
    return (m.group(1) if m else class_name).strip()


def _collisions(items: list[tuple[str, str]]) -> list[str]:
    """Given ``(component_id, overlay)`` pairs, return collision lines for any
    component id used by more than one strategy."""
    seen: dict[str, str] = {}
    dupes: list[str] = []
    for comp, overlay in items:
        if comp in seen:
            dupes.append(f"{comp!r}: {seen[comp]} AND {overlay}")
        seen[comp] = overlay
    return dupes


def test_strategy_id_collision_detector_is_not_vacuous():
    """Meta-test: the detector flags two strategies sharing a component id (the S5/S8
    ElliotV5HO shape) and passes a distinct set."""
    assert _collisions([("ElliotV5HO", "s5.yml"), ("ElliotV5HO", "s8.yml")]) == [
        "'ElliotV5HO': s5.yml AND s8.yml"
    ]
    assert _collisions([("A", "x.yml"), ("B", "y.yml")]) == []


def test_every_runnable_strategy_has_a_distinct_nt_strategy_id():
    """The commingling guard: no two runnable strategies may resolve to the same NT
    StrategyId component. Adding another e.g. ``ElliotV5HO``-classed strategy without a
    distinct class name / explicit strategy_id fails HERE, at CI, instead of silently
    mis-attributing positions live."""
    runnable = _runnable()
    items = [
        (_effective_nt_component_id(ns_cfg, cls), overlay)
        for overlay, ns_cfg, _module_file, cls in runnable
    ]
    dupes = _collisions(items)
    assert not dupes, (
        "NT StrategyId collision across the runnable fleet (commingling) — give each "
        "strategy a distinct class name or an explicit strategy:strategy_id:\n  "
        + "\n  ".join(dupes)
    )
    # Surface the proven id set for the record (visible in -v / on failure).
    assert len({c for c, _ in items}) == len(runnable), (sorted(items), len(runnable))


def test_run_py_does_not_inject_strategy_id_into_the_config():
    """Regression guard (R1 audit C1): run.py MUST NOT set
    strategy_config_dict["strategy_id"]. NT-core types StrategyConfig.strategy_id as
    StrategyId (must contain a hyphen) and builds StrategyId(f"{component_id}-{tag}")
    where component_id = config.strategy_id when set — so injecting a bare class name
    fails the hyphen rule (fleet won't boot) and injecting a full id double-appends the
    tag (changes the live id). Distinctness is enforced by the gate above, not a pin."""
    src = (NS_ROOT / "strategies" / "run.py").read_text(encoding="utf-8")
    assert 'strategy_config_dict["strategy_id"]' not in src, (
        "run.py injects strategy_id — this crashes the fleet on boot (StrategyId hyphen "
        "rule) or double-appends order_id_tag. Enforce distinctness via the fleet gate."
    )


# ── ClientOrderId namespace guard: every live process needs a non-000 tag ────

def _effective_order_id_tag(ns_cfg: Path) -> str | None:
    """Resolve the NT ``order_id_tag`` exactly through run.py's effective config path."""
    runner = _load_runner()
    cfg = yaml.safe_load(ns_cfg.read_text(encoding="utf-8")) or {}
    effective = runner._build_strategy_config_dict(  # noqa: SLF001 - intentional fleet gate
        cfg,
        dry_run=False,
        demo=True,
        testnet=False,
    )
    tag = effective.get("order_id_tag")
    return str(tag).strip() if tag is not None else None


def test_s8_effective_order_id_tag_is_strategy_prefix():
    """Regression for the 2026-07-14 S8 LA/NEAR/UNI contamination: S8 must not
    mint O-...-NT-000-* client order IDs in a single-strategy container."""
    s8_cfg = NS_ROOT / "strategies" / "S8" / "S8_ElliotV5HO_5m_Binance" / "strategy_config.yaml"

    assert _effective_order_id_tag(s8_cfg) == "S8"


def test_every_runnable_strategy_has_unique_non_default_order_id_tag():
    """Separate live containers each host one strategy, so NT-core's per-process
    default tag would be 000 in every container. The runner must provide a stable
    per-strategy tag before the order factory can generate unique client IDs."""
    items = [(_effective_order_id_tag(ns_cfg), overlay) for overlay, ns_cfg, _module, _cls in _runnable()]
    missing = [overlay for tag, overlay in items if not tag]
    defaults = [overlay for tag, overlay in items if tag in {"000", "None"}]
    dupes = _collisions([(tag or "<missing>", overlay) for tag, overlay in items])

    assert not missing, "runnable strategies missing order_id_tag: " + ", ".join(missing)
    assert not defaults, "runnable strategies still use NT-core default order_id_tag: " + ", ".join(defaults)
    assert not dupes, "duplicate order_id_tag values across runnable fleet:\n  " + "\n  ".join(dupes)


def test_every_runnable_strategy_has_a_unique_traceable_identity_tuple():
    """Manager ID, predicted NT StrategyId, and order tag must stay one-to-one.

    ``run.py`` independently compares the predicted NT StrategyId with the built
    node before ``node.run()``. This fleet gate proves the configuration side of
    that runtime assertion without starting a node or contacting a venue.
    """
    rows: list[tuple[str, str, str, str]] = []
    for overlay, ns_cfg, _module, cls in _runnable():
        cfg = yaml.safe_load(ns_cfg.read_text(encoding="utf-8")) or {}
        manager_id = str((cfg.get("nui") or {}).get("strategy_id") or "").strip()
        component = _effective_nt_component_id(ns_cfg, cls)
        order_id_tag = _effective_order_id_tag(ns_cfg) or ""
        rows.append((manager_id, f"{component}-{order_id_tag}", order_id_tag, overlay))

    for column, label in ((0, "manager StrategyId"), (1, "NT StrategyId"), (2, "order_id_tag")):
        missing = [row[3] for row in rows if not row[column]]
        values = [(row[column], row[3]) for row in rows]
        dupes = _collisions(values)
        assert not missing, f"runnable strategies missing {label}: " + ", ".join(missing)
        assert not dupes, f"duplicate {label} values across runnable fleet:\n  " + "\n  ".join(dupes)


def _readiness_decision_for_config(ns_cfg: Path):
    """Resolve the code-approved route from a real fleet config, without I/O."""
    from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment

    runner = _load_runner()
    cfg = yaml.safe_load(ns_cfg.read_text(encoding="utf-8")) or {}
    strategy_config = runner._build_strategy_config_dict(
        cfg,
        dry_run=False,
        demo=True,
        testnet=False,
    )
    exec_clients = runner._build_exec_clients(
        cfg.get("account", ""),
        "audit-key",
        "audit-secret",
        BinanceEnvironment.TESTNET,
    )
    return runner._resolve_position_readiness_decision(
        nui_strategy_id=(cfg.get("nui") or {}).get("strategy_id", ""),
        dry_run=False,
        account=cfg.get("account", ""),
        exec_clients=exec_clients,
        strategy_config=strategy_config,
        core_v1_available=True,
    )


def test_runnable_fleet_readiness_routes_require_explicit_capability_approval():
    """A fleet addition must be deliberately classified before CI admits it."""
    expected = {
        "at-v11-ho.yml": (True, "BINANCE", None),
        "ns4dca-ctl.yml": (False, None, "unsupported_adapter_capability"),
        "s3-machete-v8b.yml": (True, "BINANCE", None),
        "s4-ralli-v1.yml": (True, "BINANCE", None),
        "s5-elliot-v5ho-30m.yml": (True, "BINANCE", None),
        "s8-elliotv5ho-5m.yml": (True, "BINANCE", None),
    }
    actual = {}
    for overlay, ns_cfg, _module, _cls in _runnable():
        decision = _readiness_decision_for_config(ns_cfg)
        actual[overlay] = (decision.enabled, decision.client_id, decision.disabled_reason)

    assert actual == expected


def _build_isolated_identity_tuple(ns_cfg: Path, class_name: str) -> tuple[str, str]:
    """Build, inspect, and dispose a node without running or connecting it."""
    from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment
    from nautilus_trader.adapters.binance.factories import BinanceLiveExecClientFactory
    from nautilus_trader.config import ImportableStrategyConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.config import TradingNodeConfig
    from nautilus_trader.live.node import TradingNode

    runner = _load_runner()
    cfg = yaml.safe_load(ns_cfg.read_text(encoding="utf-8")) or {}
    strategy_config = runner._build_strategy_config_dict(
        cfg,
        dry_run=False,
        demo=False,
        testnet=True,
    )
    exec_clients = runner._build_exec_clients(
        cfg.get("account", ""),
        "identity-audit-key",
        "identity-audit-secret",
        BinanceEnvironment.TESTNET,
    )
    readiness = runner._resolve_position_readiness_decision(
        nui_strategy_id=(cfg.get("nui") or {}).get("strategy_id", ""),
        dry_run=False,
        account=cfg.get("account", ""),
        exec_clients=exec_clients,
        strategy_config=strategy_config,
        core_v1_available=True,
    )
    expected_nt_strategy_id = (
        f"{_effective_nt_component_id(ns_cfg, class_name)}-"
        f"{strategy_config['order_id_tag']}"
    )
    sys.path.insert(0, str(ns_cfg.parent))
    node = TradingNode(
        config=TradingNodeConfig(
            trader_id="IDENTITY-AUDIT",
            exec_clients=exec_clients,
            strategies=[
                ImportableStrategyConfig(
                    strategy_path=cfg["strategy_path"],
                    config_path=cfg["config_path"],
                    config=strategy_config,
                ),
            ],
            logging=LoggingConfig(log_level="ERROR"),
        ),
    )
    try:
        for client_id in exec_clients:
            node.add_exec_client_factory(client_id, BinanceLiveExecClientFactory)
        node.build()
        runner._validate_built_node_identity(
            node,
            expected_nt_strategy_id=expected_nt_strategy_id,
            position_readiness_decision=readiness,
        )
        actual_strategy_id = str(node.kernel.trader.strategy_ids()[0])
        registered = node.kernel.exec_engine.registered_clients
        registered = registered() if callable(registered) else registered
        assert len(registered) == 1
        return actual_strategy_id, str(registered[0])
    finally:
        node.dispose()
        sys.path.remove(str(ns_cfg.parent))


def test_every_runnable_strategy_builds_the_exact_audited_identity_tuple():
    """Prove actual post-build IDs without ``node.run`` or any external I/O."""
    actual = {}
    for overlay, ns_cfg, _module, cls in _runnable():
        actual[overlay] = _build_isolated_identity_tuple(ns_cfg, cls)

    assert actual == {
        "at-v11-ho.yml": ("AdaptiveTrendV11_NTStrategy-AT", "BINANCE"),
        "ns4dca-ctl.yml": ("Newstrategy4dcaCTL_NTStrategy-N4", "BINANCE"),
        "s3-machete-v8b.yml": ("MacheteV8b_NT-S3", "BINANCE"),
        "s4-ralli-v1.yml": ("RalliV1_NTStrategy-S4", "BINANCE"),
        "s5-elliot-v5ho-30m.yml": ("ElliotV5HO_30m_NTStrategy-S5", "BINANCE"),
        "s8-elliotv5ho-5m.yml": ("ElliotV5HO_NT-S8", "BINANCE"),
    }


@pytest.mark.parametrize(
    "relative_config",
    [
        "S1/S1_VisionDonchian_Binance/s1_vd_nt_config.yaml",
        "S1/S1_VisionDonchian_Binance/s1_vd_v12_config.yaml",
    ],
)
def test_s1_custom_id_configs_remain_readiness_hard_blocked(relative_config):
    ns_cfg = NS_ROOT / "strategies" / relative_config

    decision = _readiness_decision_for_config(ns_cfg)

    assert decision.enabled is False
    assert decision.client_id is None
    assert decision.disabled_reason == "unsupported_order_id_format"
