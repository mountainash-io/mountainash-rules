from mountainash_rules.core.errors import StrategyError


def test_strategy_error_is_a_value_error():
    assert issubclass(StrategyError, ValueError)
    assert str(StrategyError("unmapped")) == "unmapped"
