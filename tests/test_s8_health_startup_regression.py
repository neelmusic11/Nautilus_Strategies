import ast
from pathlib import Path


SRC = Path("strategies/S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py")


def _method_calls(method_name: str) -> list[str]:
    tree = ast.parse(SRC.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == method_name:
            calls: list[str] = []
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    fn = child.func
                    if isinstance(fn, ast.Name):
                        calls.append(fn.id)
                    elif isinstance(fn, ast.Attribute):
                        calls.append(fn.attr)
            return calls
    raise AssertionError(f"{method_name} not found")


def test_s8_writes_health_at_startup_before_first_bar():
    assert "_heartbeat" in _method_calls("on_start")


def test_s8_keeps_bar_health_heartbeat():
    assert "_heartbeat" in _method_calls("on_bar")


def test_s8_nui_heartbeat_writes_health_between_bars():
    assert "_heartbeat" in _method_calls("_nui_heartbeat")
