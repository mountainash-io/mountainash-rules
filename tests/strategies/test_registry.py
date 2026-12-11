import pytest

from mountainash_rules.core.constants import MatchStrategy
from mountainash_rules.core.strategies import registered, strategy_for


@pytest.mark.parametrize("strategy", list(MatchStrategy))
def test_every_strategy_has_exactly_one_definition(strategy):
    assert registered(strategy)
    assert strategy_for(strategy).name is strategy
    assert strategy_for(strategy) is strategy_for(strategy)
