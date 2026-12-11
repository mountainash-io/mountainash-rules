import itertools
import re

import pytest

from mountainash_rules.core.constants import DataType, MatchStrategy
from mountainash_rules.core.dimension import DimensionsMetadata
from mountainash_rules.core.strategies import strategy_for

from tests.strategies.admission_matrix import ENGINE_REFUSALS, TABLE_ADMITS
from tests.strategies.strategy_fields import dimension_for, field_for

PAIRS = list(itertools.product(MatchStrategy, DataType))


@pytest.mark.parametrize(("strategy", "data_type"), PAIRS)
def test_engine_role_equals_what_dimensions_metadata_accepted_on_develop(strategy, data_type):
    field, definition = field_for(data_type), strategy_for(strategy)
    expected = ENGINE_REFUSALS[(strategy.value, data_type.value)]
    assert definition.admits(field, "engine") is (expected is None)
    assert definition.refusal(field) == expected
    if expected is not None:  # `DimensionsMetadata` itself raises, checked separately from the definition's plain message
        with pytest.raises(ValueError, match=re.escape(expected)):
            DimensionsMetadata(fields=(field,), dimensions=(dimension_for(strategy),))


@pytest.mark.parametrize(("strategy", "data_type"), PAIRS)
def test_table_role_equals_what_prevalidation_accepted_on_develop(strategy, data_type):
    expected = TABLE_ADMITS[(strategy.value, data_type.value)]
    assert strategy_for(strategy).admits(field_for(data_type), "table") is expected


def test_float_exact_is_engine_admitted_and_table_rejected():
    float_field = field_for(DataType.FLOAT)
    exact = strategy_for(MatchStrategy.EXACT)
    assert exact.admits(float_field, "engine") and not exact.admits(float_field, "table")
