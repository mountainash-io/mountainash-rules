"""Valid ContextField and Dimension declarations for every (strategy, data type) pair."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from mountainash_rules.core.constants import DataType, MatchStrategy
from mountainash_rules.core.dimension import ContextField, Dimension

_WILDCARDS = {
    DataType.STR: "*", DataType.INT: -999, DataType.FLOAT: -999.0, DataType.DECIMAL: Decimal("-99.99"),
    DataType.BOOL: None, DataType.DATE: date(1900, 1, 1), DataType.DATETIME: datetime(1900, 1, 1),
}


def field_for(data_type: DataType) -> ContextField:
    extra = {"precision": 8, "scale": 2, "rounding": "half_to_even"} if data_type is DataType.DECIMAL else {}
    extra |= {"datetime_unit": "s", "timezone": "naive"} if data_type is DataType.DATETIME else {}
    wildcard = _WILDCARDS[data_type]
    return ContextField(name="f", data_type=data_type, wildcard=wildcard, wildcard_declared=True, **extra)


def dimension_for(strategy: MatchStrategy) -> Dimension:
    if strategy is MatchStrategy.RANGE:
        return Dimension(dimension_name="d", context_field="f", match_strategy=strategy, range_min_field="lo", range_max_field="hi")
    if strategy is MatchStrategy.CONTEXT_REGEX:
        return Dimension(dimension_name="d", context_field="f", match_strategy=strategy, regex_pattern="^a")
    return Dimension(dimension_name="d", context_field="f", match_strategy=strategy, rule_field="c")


_SAMPLES = {
    DataType.STR: "EU", DataType.INT: 5, DataType.FLOAT: 1.5, DataType.DECIMAL: Decimal("1.00"),
    DataType.BOOL: True, DataType.DATE: date(2020, 1, 1), DataType.DATETIME: datetime(2020, 1, 1),
}


def sample_rules(strategy: MatchStrategy, data_type: DataType) -> dict:
    """A one-rule rules table whose columns match ``dimension_for(strategy)`` and carry a valid value of the type."""
    value = _SAMPLES[data_type]
    if strategy is MatchStrategy.RANGE:
        return {"rule_id": ["r"], "lo": [value], "hi": [value]}
    if strategy in (MatchStrategy.SET_MEMBERSHIP, MatchStrategy.SET_EXCLUSION):
        return {"rule_id": ["r"], "c": [[value]]}
    if strategy is MatchStrategy.PRESENCE:
        return {"rule_id": ["r"], "c": ["IS_NULL"]}
    if strategy is MatchStrategy.OUTCOME:
        return {"rule_id": ["r"], "c": [1]}
    if strategy is MatchStrategy.CONTEXT_REGEX:
        return {"rule_id": ["r"]}
    return {"rule_id": ["r"], "c": [value]}
