from strategies import run


def test_derive_nt_strategy_id_uses_class_name_and_order_tag():
    assert run._derive_nt_strategy_id(
        "S3.S3_MacheteV8b_Binance.MacheteV8b_NT:MacheteV8b_NT",
        {"order_id_tag": "S3"},
    ) == "MacheteV8b_NT-S3"


def test_derive_nt_strategy_id_respects_explicit_component_id():
    assert run._derive_nt_strategy_id(
        "pkg.mod:StrategyClass",
        {"strategy_id": "CustomComponent", "order_id_tag": "C1"},
    ) == "CustomComponent-C1"
