"""Conformance 3: rules with equal signatures mean the same thing."""

import itertools

import pytest

from mountainash_rules.core import regions as reg
from mountainash_rules.core.constants import DataType, MatchStrategy as M
from mountainash_rules.core.dimension import ContextField, Dimension, DimensionsMetadata
from mountainash_rules.core.strategies import strategy_for

from tests.decision_table.construction_support import rules_relation
from tests.strategies.cases import CASES, MISSING


def _keys(rel, definition, dim):
    """Per-rule tuple of (wildcard, missing, payload) signature values, by rule ``idx``."""
    schema = rel.collect_schema(allow_execution=False)
    columns, names = [], []
    for i, (wildcard, missing, payload) in enumerate(definition.signature(dim, schema)):
        columns += [wildcard.alias(f"w{i}"), missing.alias(f"m{i}"), payload.alias(f"p{i}")]
        names += [f"w{i}", f"m{i}", f"p{i}"]
    rows = rel.with_columns(*columns).select("idx", *names).to_dicts()
    return {row["idx"]: tuple(repr(row[n]) for n in names) for row in rows}


def _is_mixed(case, cells):
    marker = case.field.wildcard
    return (
        strategy_for(case.strategy).is_set
        and case.field.wildcard_declared
        and marker is not None
        and isinstance(cells[0], list)
        and marker in cells[0]
        and len(cells[0]) > 1
    )


@pytest.mark.parametrize(
    "case",
    [c for c in CASES if c.role == "engine" and strategy_for(c.strategy).operand_shape(c.dimension()) != "none"],
    ids=lambda c: c.label,
)
def test_equal_signatures_imply_equal_meaning(backend_name, case):
    dim = DimensionsMetadata(fields=(case.field,), dimensions=(case.dimension(),)).dimensions[0]
    definition = strategy_for(case.strategy)
    keys = _keys(rules_relation(backend_name, case.frame()), definition, dim)
    groups = {}
    for idx, key in keys.items():
        if not _is_mixed(case, case.rules[idx]):  # D10: mixed-marker sets are rejected before signing
            groups.setdefault(key, []).append(idx)
    for members in groups.values():
        for a, b in itertools.combinations(members, 2):
            region_a = definition.region(dim, case.rules[a], case.role)
            region_b = definition.region(dim, case.rules[b], case.role)
            for value in case.domain:
                if value is not MISSING:
                    assert reg.contains(region_a, value) == reg.contains(region_b, value), (
                        case.label,
                        case.rules[a],
                        case.rules[b],
                        value,
                    )


def _signatures(backend_name, field, strategy, column):
    dim = DimensionsMetadata(
        fields=(field,),
        dimensions=(Dimension(dimension_name="d", context_field=field.name, match_strategy=strategy, rule_field="c"),),
    ).dimensions[0]
    rel = rules_relation(backend_name, {"idx": list(range(len(column))), "c": column})
    keys = _keys(rel, strategy_for(strategy), dim)
    return [keys[i] for i in range(len(column))]


def test_declared_normalisations_hold(backend_name):
    from decimal import Decimal

    region = ContextField(name="region", data_type=DataType.STR, wildcard="*")
    sets = _signatures(backend_name, region, M.SET_MEMBERSHIP, [["US", "EU", "EU"], ["EU", "US"], ["*"], ["*"], ["EU"]])
    assert sets[0] == sets[1]  # order and repetition
    assert sets[2] == sets[3]  # singleton marker is the wildcard
    assert sets[1] != sets[4]
    exact = _signatures(backend_name, region, M.EXACT, ["*", "*", "EU", "eu"])
    assert exact[0] == exact[1]  # wildcard rows share one payload
    assert exact[2] != exact[3]  # distinct authored payloads stay distinct (no converse required)
    amount = ContextField(
        name="amount",
        data_type=DataType.DECIMAL,
        precision=8,
        scale=2,
        rounding="half_to_even",
        wildcard=Decimal("-99.99"),
    )
    decimals = _signatures(backend_name, amount, M.EXACT, [Decimal("2.0"), Decimal("2.00"), Decimal("2.01")])
    assert decimals[0] == decimals[1] and decimals[1] != decimals[2]
