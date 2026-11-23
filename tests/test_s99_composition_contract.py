"""Static contract for the bounded S99 v1-mixin remediation.

This module deliberately parses source instead of importing the strategy.  The gate
therefore cannot initialize Nautilus Trader, a strategy runner, or a venue client.
"""

from __future__ import annotations

import ast
import copy
import hashlib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "strategies/S99/doomed/Doomed_NT.py"

DEPRECATED_MODULES = {
    "strategies.shared.daily_pnl_kill_mixin",
    "strategies.shared.order_lifecycle_mixin",
    "strategies.shared.position_metadata_mixin",
    "strategies.shared.sl_gate_mixin",
}
EXPECTED_BASES = [
    "PositionMetadataForwarder",
    "OrderEventLogForwarder",
    "RiskGateForwarder",
    "Strategy",
]
EXPECTED_SERVICES = {
    "DailyPnLKillService",
    "OrderEventLogForwarder",
    "OrderLogService",
    "PositionMetadataForwarder",
    "PositionMetadataService",
    "RiskGateForwarder",
    "SLGateService",
}
EXPECTED_SERVICE_MARKER = (
    "OrderLogService",
    "PositionMetadataService",
    "SLGateService",
    "DailyPnLKillService",
)

# These are semantic AST digests from the authorized clean base
# 0aa85dae7a3764c57eda2b80b9249b105c8dabec.  They freeze the S99 configuration,
# signal, bar, order, position, preload, and venue-preflight logic outside the
# explicitly authorized composition seam. No-interpolation f-strings are normalized
# to their equivalent string constants so the required F541 correction remains
# behavior-neutral without masking any executable interpolation.
UNCHANGED_AST_SHA256 = {
    "DoomedConfig": "a243adcdf02da37da65739e3f32d2cc0266dde382a333a3f60874dd632d1efd5",
    "_EntryMeta": "22998cf4d872e08510b164e0def28db8a6db1d954687ed833464f16bda1a4774",
    "_SymState": "d8ba7dff92b924d1f4bd8730fde5afc8f3f5b46399b544712cb573852ada2403",
    "_close_position": "8ae63bd114f3c02357c220a7d9ef8d43e7736a6852a215cf8e60b14fefc81348",
    "_entry_signal": "e2be1bda45e671276bbbd23338cf6fa7e2022a4249af29bb5cfb5f8b0218e7c3",
    "_exit_signal": "68bb4ded28d114efdfd8d7242200ded48a1a4abc0c56f6fcca4919621f9aa85e",
    "_fetch_bnb_burn_status": "ed02b7559183b4f83ed5485312985944dda5c6307071d993ca3a240590cab13b",
    "_load_first_bar_ts": "e74f8a5dfae7a92f4a9f32d9cd30bb96c4ccd16bbd029dba2209b5654ce15939",
    "_open_position": "9b8cadfd7de40778e0b12f19de6860febc3805b0bf3d893d969e8d76779f0707",
    "_preload_from_db": "42d14e66584b91ebd9527c9e43d04c850acde686583e41b295afd58212eae5e6",
    "_process_bar": "48f844a1fd78ea89f02391d9a9584fefab3374ed9f4a92fbcbfb95443c0fc446",
    "on_bar": "49a5a158323789491acedea60f7c17b3201ee3166ee81b0b40bdbeb0bccf1f26",
}


def _tree() -> ast.Module:
    return ast.parse(SOURCE.read_text(encoding="utf-8"), filename=str(SOURCE))


def _class(tree: ast.Module, name: str) -> ast.ClassDef:
    matches = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == name]
    assert len(matches) == 1, f"expected one {name} class, found {len(matches)}"
    return matches[0]


def _method(strategy: ast.ClassDef, name: str) -> ast.FunctionDef:
    matches = [
        node
        for node in strategy.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    assert len(matches) == 1, f"expected one Doomed_NT.{name}, found {len(matches)}"
    return matches[0]


def _statement_source(function: ast.FunctionDef) -> list[str]:
    return [ast.unparse(statement) for statement in function.body]


class _NoInterpolationFStringNormalizer(ast.NodeTransformer):
    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.AST:
        node = self.generic_visit(node)
        if all(
            isinstance(value, ast.Constant) and isinstance(value.value, str)
            for value in node.values
        ):
            text = "".join(value.value for value in node.values)
            return ast.copy_location(ast.Constant(value=text), node)
        return node


def _ast_sha256(node: ast.AST) -> str:
    normalized = _NoInterpolationFStringNormalizer().visit(copy.deepcopy(node))
    ast.fix_missing_locations(normalized)
    payload = ast.dump(
        normalized, annotate_fields=True, include_attributes=False
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def test_s99_uses_the_canonical_four_service_composition() -> None:
    tree = _tree()
    imported_modules = {
        node.module for node in tree.body if isinstance(node, ast.ImportFrom)
    }
    assert not (imported_modules & DEPRECATED_MODULES)

    service_imports = [
        node
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "strategies.shared.services"
    ]
    assert len(service_imports) == 1
    assert {alias.name for alias in service_imports[0].names} == EXPECTED_SERVICES

    strategy = _class(tree, "Doomed_NT")
    assert [ast.unparse(base) for base in strategy.bases] == EXPECTED_BASES

    marker = [
        node
        for node in strategy.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "_NTV3_COMPOSED_SERVICES"
    ]
    assert len(marker) == 1
    assert ast.literal_eval(marker[0].value) == EXPECTED_SERVICE_MARKER

    init_statements = _statement_source(_method(strategy, "__init__"))
    for statement in (
        "self._pos_meta = PositionMetadataService(self, _EntryMeta)",
        "self._sl_gate = SLGateService(strategy=self, cfg=config)",
        "self._daily_kill = DailyPnLKillService(threshold=0.08)",
        "self._order_log = OrderLogService(strategy_id='')",
    ):
        assert statement in init_statements

    start_statements = _statement_source(_method(strategy, "on_start"))
    assert "self._order_log = OrderLogService(strategy_id=str(self.id))" in start_statements
    assert not any("_init_order_lifecycle" in statement for statement in start_statements)
    assert not any("_init_metadata_mixin" in statement for statement in start_statements)

    observe_statements = _statement_source(_method(strategy, "_sl_observe_close"))
    assert observe_statements == ["self._sl_gate._sl_observe_close(canon, close)"]


def test_s99_keeps_the_local_event_dispatch_contract() -> None:
    strategy = _class(_tree(), "Doomed_NT")
    denied = _statement_source(_method(strategy, "on_order_denied"))
    assert denied == [
        "self._order_log.log_denial(event, 'DENIED', str(event.reason))",
        "super().on_order_denied(event)",
    ]

    expected_handlers = {
        "on_order_filled": [
            "self._order_log.log_event(event, 'FILLED')",
            "super().on_order_filled(event)",
            "from strategies.shared import fill_handlers",
            "coid = event.client_order_id.value",
            "if coid in self._pending_entry_ctx:\n"
            "    fill_handlers.handle_entry_fill(self, event)\n"
            "elif coid in self._pending_exit_ctx:\n"
            "    fill_handlers.handle_exit_fill(self, event)",
        ],
        "on_order_rejected": [
            "self._order_log.log_denial(event, 'REJECTED', str(event.reason))",
            "super().on_order_rejected(event)",
            "from strategies.shared import fill_handlers",
            "fill_handlers.handle_rejection(self, event)",
        ],
        "on_order_canceled": [
            "self._order_log.log_event(event, 'CANCELED')",
            "super().on_order_canceled(event)",
            "from strategies.shared import fill_handlers",
            "fill_handlers.handle_cancel_or_expire(self, event)",
        ],
        "on_order_expired": [
            "self._order_log.log_event(event, 'EXPIRED')",
            "super().on_order_expired(event)",
            "from strategies.shared import fill_handlers",
            "fill_handlers.handle_cancel_or_expire(self, event)",
        ],
    }
    for method_name, expected_statements in expected_handlers.items():
        assert _statement_source(_method(strategy, method_name)) == expected_statements


def test_s99_runtime_ast_outside_the_composition_seam_is_unchanged() -> None:
    tree = _tree()
    strategy = _class(tree, "Doomed_NT")
    class_nodes = {
        node.name: node for node in tree.body if isinstance(node, ast.ClassDef)
    }
    method_nodes = {
        node.name: node for node in strategy.body if isinstance(node, ast.FunctionDef)
    }
    actual = {
        name: _ast_sha256(class_nodes[name] if name in class_nodes else method_nodes[name])
        for name in UNCHANGED_AST_SHA256
    }
    assert actual == UNCHANGED_AST_SHA256
