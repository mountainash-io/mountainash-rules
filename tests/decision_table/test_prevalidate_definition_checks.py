from decimal import Decimal

import pytest

from mountainash_rules.core.constants import DataType
from mountainash_rules.core.constants import MatchStrategy as M
from mountainash_rules.core.dimension import ContextField, Dimension, DimensionsMetadata
from mountainash_rules.decision_table.prevalidate import DataContractError, prevalidate

from tests.decision_table.construction_support import rules_relation


def _metadata(field, strategy, **dim):
    return DimensionsMetadata(
        uuid_column="rule_id", fields=(field,),
        dimensions=(Dimension(dimension_name="d", context_field=field.name, match_strategy=strategy, **dim),),
    )


def _kinds(backend_name, data, metadata):
    with pytest.raises(DataContractError) as caught:
        prevalidate(rules_relation(backend_name, data), metadata)
    return {f.kind: f for f in caught.value.breaches}, caught.value.warnings


@pytest.mark.parametrize("strategy", [M.SET_MEMBERSHIP, M.SET_EXCLUSION])
def test_a_set_mixing_the_marker_with_values_is_rejected(backend_name, strategy):
    field = ContextField(name="region", data_type=DataType.STR, wildcard="*")
    breaches, _ = _kinds(backend_name, {"rule_id": ["dirty", "ok"], "r": [["*", "EU"], ["EU", "US"]]}, _metadata(field, strategy, rule_field="r"))
    assert breaches["mixed_wildcard_set"].rule_uuids == ("dirty",)


def test_singleton_marker_and_values_only_sets_are_accepted(backend_name):
    field = ContextField(name="region", data_type=DataType.STR, wildcard="*")
    validated = prevalidate(
        rules_relation(backend_name, {"rule_id": ["w", "v"], "r": [["*"], ["EU", "US"]]}),
        _metadata(field, M.SET_MEMBERSHIP, rule_field="r"),
    )
    assert validated.warnings == ()


def test_mixed_marker_set_over_int_field(backend_name):
    field = ContextField(name="n", data_type=DataType.INT, wildcard=-999)
    breaches, _ = _kinds(backend_name, {"rule_id": ["dirty"], "r": [[-999, 5]]}, _metadata(field, M.SET_MEMBERSHIP, rule_field="r"))
    assert breaches["mixed_wildcard_set"].rule_uuids == ("dirty",)


def test_mixed_rule_is_not_also_reported_duplicate_or_unsatisfiable(backend_name):
    field = ContextField(name="region", data_type=DataType.STR, wildcard="*")
    breaches, warnings = _kinds(backend_name, {"rule_id": ["dirty", "clean"], "r": [["*", "EU"], ["*"]]}, _metadata(field, M.SET_MEMBERSHIP, rule_field="r"))
    assert "duplicate_rule" not in breaches
    assert all(w.kind != "unsatisfiable_rule" for w in warnings)


def _amount(rounding="half_to_even"):
    return ContextField(name="amount", data_type=DataType.DECIMAL, precision=8, scale=2, rounding=rounding, wildcard=Decimal("-99.99"))


def test_decimal_exact_value_finer_than_scale_is_rejected_and_named(backend_name):
    breaches, _ = _kinds(backend_name, {"rule_id": ["fine", "coarse"], "a": [Decimal("1.005"), Decimal("1.00")]}, _metadata(_amount(), M.EXACT, rule_field="a"))
    finding = breaches["decimal_scale_exceeded"]
    assert finding.rule_uuids == ("fine",)
    assert "1.005" in finding.detail and "more than 2 decimal places" in finding.detail


def test_decimal_marker_is_exempt_and_endpoints_are_checked(backend_name):
    metadata = _metadata(_amount(), M.RANGE, range_min_field="lo", range_max_field="hi")
    prevalidate(rules_relation(backend_name, {"rule_id": ["w"], "lo": [Decimal("-99.99")], "hi": [Decimal("5.00")]}), metadata)
    breaches, _ = _kinds(backend_name, {"rule_id": ["bad"], "lo": [Decimal("1.00")], "hi": [Decimal("2.0001")]}, metadata)
    assert breaches["decimal_scale_exceeded"].rule_uuids == ("bad",)


def test_decimal_set_element_finer_than_scale(backend_name):
    breaches, _ = _kinds(
        backend_name,
        {"rule_id": ["bad", "ok"], "a": [[Decimal("1.001"), Decimal("2.00")], [Decimal("1.00")]]},
        _metadata(_amount(), M.SET_MEMBERSHIP, rule_field="a"),
    )
    assert breaches["decimal_scale_exceeded"].rule_uuids == ("bad",)


def test_float_exact_is_rejected_for_tables_with_unsupported_strategy_type(backend_name):
    field = ContextField(name="x", data_type=DataType.FLOAT, wildcard=-1.0)
    breaches, _ = _kinds(backend_name, {"rule_id": ["r"], "x": [1.5]}, _metadata(field, M.EXACT, rule_field="x"))
    assert "unsupported_strategy_type" in breaches


def test_prevalidation_admission_matches_the_frozen_develop_matrix(backend_name):
    import itertools

    from tests.strategies.admission_matrix import ENGINE_REFUSALS, TABLE_ADMITS
    from tests.strategies.strategy_fields import dimension_for, field_for, sample_rules

    mismatches = []
    for strategy, data_type in itertools.product(M, DataType):
        if ENGINE_REFUSALS[(strategy.value, data_type.value)] is not None:
            continue  # the engine refuses the dimension; metadata cannot be built
        metadata = DimensionsMetadata(
            uuid_column="rule_id", fields=(field_for(data_type),), dimensions=(dimension_for(strategy),)
        )
        try:
            prevalidate(rules_relation(backend_name, sample_rules(strategy, data_type)), metadata)
            kinds = set()
        except DataContractError as exc:
            kinds = {finding.kind for finding in exc.breaches}
        if ("unsupported_strategy_type" in kinds) is TABLE_ADMITS[(strategy.value, data_type.value)]:
            mismatches.append((strategy.value, data_type.value))
    assert mismatches == []


def test_conflict_is_recomputed_after_removing_a_malformed_row(backend_name):
    from mountainash_rules.core.aggregate import Aggregate

    fee = Aggregate(output_name="fee", contribution_column="fee", data_type=DataType.INT)
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        fields=(_amount(),),
        dimensions=(Dimension(dimension_name="d", context_field="amount", match_strategy=M.EXACT, rule_field="a"),),
        outputs=(fee,),
    )
    # a and b: valid scale-2 rows with equal outputs (a duplicate). bad: 1.001 rounds to their condition but carries another output,
    # so before suppression the three rows form a conflict; once the malformed row is removed only the duplicate remains.
    data = {"rule_id": ["a", "b", "bad"], "a": [Decimal("1.00"), Decimal("1.00"), Decimal("1.001")], "fee": [5, 5, 9]}
    breaches, _ = _kinds(backend_name, data, metadata)
    assert breaches["decimal_scale_exceeded"].rule_uuids == ("bad",)
    assert breaches["duplicate_rule"].rule_uuids == ("a", "b")
    assert "conflicting_rule" not in breaches


def test_a_uuid_with_a_malformed_row_is_excluded_from_duplicate_rule_entirely(backend_name):
    metadata = _metadata(_amount(), M.EXACT, rule_field="a")
    # UUID `a` has a malformed row (1.001) and a well-formed row (1.00) that equals `b`'s condition. Dropping only the malformed row
    # would report a duplicate containing `a`; spec §2.3 excludes every UUID reported for a malformed cell.
    data = {"rule_id": ["a", "a", "b"], "a": [Decimal("1.001"), Decimal("1.00"), Decimal("1.00")]}
    with pytest.raises(DataContractError) as caught:
        prevalidate(rules_relation(backend_name, data), metadata)
    findings = {}
    for finding in caught.value.breaches:
        findings.setdefault(finding.kind, []).append(finding)
    assert [f.rule_uuids for f in findings["decimal_scale_exceeded"]] == [("a",)]
    assert all("a" not in f.rule_uuids for f in findings.get("duplicate_rule", []) + findings.get("conflicting_rule", []))


@pytest.mark.parametrize("data_type", [DataType.STR, DataType.BOOL, DataType.INT])
def test_outcome_operand_is_admitted_on_any_field_type(backend_name, data_type):
    import polars as pl

    from tests.strategies.strategy_fields import field_for

    field = field_for(data_type)
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        fields=(field,),
        dimensions=(Dimension(dimension_name="d", context_field=field.name, match_strategy=M.OUTCOME, rule_field="c"),),
    )
    data = pl.DataFrame({"rule_id": ["a", "b", "c"], "c": pl.Series([1, -1, 0], dtype=pl.Int8)})
    validated = prevalidate(rules_relation(backend_name, data), metadata)  # an int8 OUTCOME operand is valid whatever the field type
    assert validated.warnings == ()
