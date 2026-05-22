#!/usr/bin/env python3
"""Sweep tool: validate strategy YAMLs against their dataclass schemas.

Per AUD-035 / canonical-plan W1.T1 / LD-36 sweep step. Walks every live
strategy YAML, resolves its `config_path:` to the corresponding msgspec.Struct
Config class, and reports YAML keys under the `strategy:` block that the Config
does NOT declare as fields. These are the keys that will be REJECTED at boot
once `forbid_unknown_fields=True` ships on each Config class.

Invocation:
    cd /home/neelesh/Nautilus_Strategies
    python -m strategies.shared.validate_yamls            # enumerate, exit 0
    python -m strategies.shared.validate_yamls --strict   # exit 1 on any drift
    python -m strategies.shared.validate_yamls --yaml PATH

Exit codes:
    0 — sweep complete, no drift detected (or --strict not set).
    1 — sweep complete, at least one YAML has unknown keys AND --strict was set.
    2 — fatal: a YAML could not be loaded or its Config could not be resolved
        (occurs in both default and strict mode; surfaces broken inputs).
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys
import traceback
from pathlib import Path
from typing import Any

import yaml

REPO_DEFAULT = Path(os.environ.get("NS_REPO", "/home/neelesh/Nautilus_Strategies"))


def discover_yamls(repo: Path) -> list[Path]:
    """Find every strategy_config*.yaml under strategies/S*/<Dir>/.

    Filters: must declare `config_path`. The override block can be either
    `strategy:` (8 strategies) or `config:` (S4 + S5); both are handled in
    validate_yaml() — discovery does not pre-filter on that key. Archived
    subtrees are skipped.
    """
    found: list[Path] = []
    strategies_root = repo / "strategies"
    if not strategies_root.exists():
        return found
    for s_dir in sorted(strategies_root.glob("S*")):
        if not s_dir.is_dir():
            continue
        for sub_dir in sorted(s_dir.iterdir()):
            if not sub_dir.is_dir() or sub_dir.name == "archived":
                continue
            for y in sorted(sub_dir.glob("*.yaml")):
                if "archived" in y.parts:
                    continue
                try:
                    text = y.read_text(errors="replace")
                except OSError:
                    continue
                if "config_path" in text:
                    found.append(y)
    return found


def import_from_file(file_path: Path, class_name: str, repo: Path = REPO_DEFAULT) -> Any:
    """Generic helper: load a Python file via importlib and return getattr(class_name).

    Used by validate_yamls' YAML-anchored resolver AND by the W1.T1 test files
    (tests/test_yaml_typo_loud_fail.py + tests/test_forbid_unknown_fields_coverage.py).
    Keeping the import logic in one place avoids drift between the sweep tool
    and the CI gates that enforce the same contract.

    Adds `repo` to sys.path (idempotent) so `from strategies.shared.* import …`
    statements inside the loaded file resolve. Registers the synthetic module in
    sys.modules BEFORE exec_module so dataclass / msgspec decorators that look
    up `sys.modules.get(cls.__module__)` during class definition find the module
    they're currently executing in.
    """
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    unique = f"_validate_yamls_{file_path.stem}_{class_name}"
    spec = importlib.util.spec_from_file_location(unique, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"spec_from_file_location failed for {file_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[unique] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if not hasattr(module, class_name):
            sys.modules.pop(unique, None)
    return getattr(module, class_name)


def resolve_config_class(yaml_path: Path, config_path: str, repo: Path) -> Any:
    """YAML-anchored Config resolver: `Module:ClassName` from `config_path` →
    Python class. Looks for `<Module>.py` next to the YAML (or under `core/`).
    """
    mod_name, _, class_name = config_path.partition(":")
    mod_name = mod_name.strip().strip("'\"")
    class_name = class_name.strip().strip("'\"")
    if not mod_name or not class_name:
        raise ValueError(f"config_path malformed: {config_path!r}")

    strategy_dir = yaml_path.parent
    candidates = [
        strategy_dir / f"{mod_name}.py",
        strategy_dir / "core" / f"{mod_name}.py",
    ]
    mod_file = next((c for c in candidates if c.exists()), None)
    if mod_file is None:
        raise FileNotFoundError(
            f"module file for config_path={config_path!r} not found "
            f"(tried: {[str(c) for c in candidates]})"
        )
    return import_from_file(mod_file, class_name, repo)


def _known_fields(cls: Any) -> set[str]:
    """Get the declared field names. Handles msgspec.Struct + dataclass."""
    fields = getattr(cls, "__struct_fields__", None)
    if fields:
        return set(fields)
    try:
        import dataclasses

        if dataclasses.is_dataclass(cls):
            return {f.name for f in dataclasses.fields(cls)}
    except Exception:
        pass
    return set()


def validate_yaml(yaml_path: Path, repo: Path) -> dict[str, Any]:
    """Validate one YAML. Returns dict with keys:
        config_class, known_fields, yaml_keys, unknown_keys  — happy path
        error                                                — failure
    """
    try:
        with yaml_path.open() as fp:
            doc = yaml.safe_load(fp) or {}
    except Exception as e:
        return {"error": f"yaml.safe_load failed: {e!r}"}

    cfg_path = (doc.get("config_path") or "").strip().strip("'\"")
    if not cfg_path:
        return {"error": "no config_path declared"}

    # Override block: 8 strategies use `strategy:`, S4/S5 use `config:`.
    # Accept either; report which key was actually present.
    override_key: str | None = None
    override: dict[str, Any] = {}
    for candidate in ("strategy", "config"):
        v = doc.get(candidate)
        if isinstance(v, dict):
            override_key = candidate
            override = v
            break
    if override_key is None:
        return {"error": "neither `strategy:` nor `config:` block found (or not a dict)"}

    try:
        cls = resolve_config_class(yaml_path, cfg_path, repo)
    except Exception as e:
        return {"error": f"config resolve failed: {type(e).__name__}: {e}"}

    known = _known_fields(cls)
    if not known:
        return {"error": f"no field metadata exposed by {cls.__name__}"}

    unknown = sorted(k for k in override.keys() if k not in known)
    return {
        "config_class": cls.__name__,
        "override_key": override_key,
        "known_fields": len(known),
        "yaml_keys": len(override),
        "unknown_keys": unknown,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--strict", action="store_true",
                    help="exit 1 if any YAML has unknown keys")
    ap.add_argument("--yaml", type=Path,
                    help="validate a single YAML path (overrides discovery)")
    ap.add_argument("--repo", type=Path, default=REPO_DEFAULT,
                    help=f"NS repo root (default: {REPO_DEFAULT})")
    ap.add_argument("--verbose", action="store_true", help="print tracebacks on import errors")
    args = ap.parse_args()

    yamls = [args.yaml] if args.yaml else discover_yamls(args.repo)
    if not yamls:
        print("validate_yamls: no YAMLs discovered", file=sys.stderr)
        return 2

    print(f"validate_yamls: scanning {len(yamls)} YAML(s) under {args.repo}")
    total_unknown = 0
    fatal = 0
    drift = 0

    for y in yamls:
        result = validate_yaml(y, args.repo)
        try:
            rel = y.relative_to(args.repo)
        except ValueError:
            rel = y

        if "error" in result:
            fatal += 1
            print(f"  [ERROR]  {rel}: {result['error']}")
            if args.verbose:
                traceback.print_exc()
            continue

        unknown = result["unknown_keys"]
        if unknown:
            drift += 1
            total_unknown += len(unknown)
            print(
                f"  [DRIFT]  {rel} ({result['config_class']}): "
                f"{len(unknown)} unknown YAML keys → {unknown}"
            )
        else:
            print(
                f"  [OK]     {rel} ({result['config_class']}): "
                f"{result['yaml_keys']}/{result['known_fields']} fields declared"
            )

    print(
        f"validate_yamls: yamls={len(yamls)}  ok={len(yamls) - drift - fatal}  "
        f"drift={drift}  fatal={fatal}  total_unknown_keys={total_unknown}"
    )

    if fatal:
        return 2
    if args.strict and total_unknown > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
