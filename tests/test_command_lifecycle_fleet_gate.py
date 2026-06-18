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

import os
import re
from pathlib import Path

import pytest

NS_ROOT = Path(__file__).resolve().parents[1]  # …/Nautilus_Strategies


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
        src = module_file.read_text(encoding="utf-8")
        # Either installs directly (inline group S6/S11) or via the shared
        # register_force_exit_callback (wiring group S2/S3/S4/S5/S8 — that helper
        # calls install_command_lifecycle).
        if "install_command_lifecycle(" not in src and "register_force_exit_callback(" not in src:
            missing.append(f"{overlay} ({module_file.name}:{cls})")
    assert not missing, (
        "these runnable strategies do NOT install the command lifecycle (operator "
        "force_exit would never reach them) — see dev_plan/15 §6b: " + ", ".join(missing)
    )


# ── no runnable strategy rides the dead SDK-daemon force_exit path ───────────

def test_no_runnable_strategy_registers_daemon_force_exit():
    offenders = []
    for overlay, _cfg, module_file, _cls in _runnable():
        src = module_file.read_text(encoding="utf-8")
        if ('set_command_callback("force_exit"' in src
                or "set_command_callback('force_exit'" in src):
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
    assert "install_command_lifecycle(" in tmpl.read_text(encoding="utf-8"), (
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
