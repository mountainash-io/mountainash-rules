"""Prevalidation's check catalogue: one unkeyed ValidationRunner run, mapped back to findings."""

from __future__ import annotations

from decimal import Decimal

import mountainash as ma
import polars as pl
import pytest

from mountainash_rules.core.aggregate import Aggregate
from mountainash_rules.core.constants import DataType, MatchStrategy as M
from mountainash_rules.core.dimension import ContextField, Dimension, DimensionsMetadata
from mountainash_rules.core.strategies import Check, strategy_for
from mountainash_rules.decision_table import prevalidate_checks as pc
from mountainash_rules.decision_table.prevalidate import DataContractError, prevalidate

from tests.decision_table.construction_support import rules_relation

REGION = ContextField(name="region", data_type=DataType.STR, wildcard="*")
PRES = Dimension(dimension_name="pres", context_field="region", match_strategy=M.PRESENCE, rule_field="pres")
SCORE = Aggregate(scope="s", output_name="score", contribution_column="score", data_type=DataType.INT)
METADATA = DimensionsMetadata(
    uuid_column="rule_id", scope_column="scope", fields=(REGION,), dimensions=(PRES,), outputs=(SCORE,)
)


def _data(uuids, pres):
    return {"rule_id": uuids, "scope": ["s"] * len(uuids), "pres": pres, "score": [1] * len(uuids)}


def _error(backend_name, data, metadata=METADATA):
    with pytest.raises(DataContractError) as caught:
        prevalidate(rules_relation(backend_name, data), metadata)
    return caught.value


def test_catalogue_ids_are_unique_and_every_check_has_metadata(backend_name):
    schema = rules_relation(backend_name, _data(["R1"], ["IS_NULL"])).collect_schema(allow_execution=False)
    catalogue = pc.build_catalogue(METADATA, schema, frozenset({"pres"}), True)
    ids = [rule.id for rule in catalogue.rules]
    assert len(ids) == len(set(ids)) and set(ids) == set(catalogue.meta)
    assert {"duplicate_uuid", "missing_uuid", "invalid_presence_value::pres"} <= set(ids)


def test_one_finding_per_failing_check_and_per_duplicate_group(backend_name):
    error = _error(backend_name, _data(["R1", "R2", "R2", "R3", "R4", "R4"], ["IS_NULL", "BOGUS", "IS_NOT_NULL", "BAD2", "*", "*"]))
    by_kind = {}
    for finding in error.breaches:
        by_kind.setdefault(finding.kind, []).append(finding)
    assert [f.rule_uuids for f in by_kind["duplicate_uuid"]] == [("R2",), ("R4",)]  # separate groups, as today
    assert [f.detail for f in by_kind["duplicate_uuid"]] == ["Duplicate UUID in scope 's'"] * 2
    assert [f.rule_uuids for f in by_kind["invalid_presence_value"]] == [("R2", "R3")]  # one finding per check
    assert all(f.severity == "error" for f in error.breaches)


def test_warning_checks_map_to_warning_findings_and_do_not_raise(backend_name):
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        fields=(REGION,),
        dimensions=(Dimension(dimension_name="regions", context_field="region", match_strategy=M.SET_MEMBERSHIP, rule_field="regions"),),
    )
    data = {"rule_id": ["r1", "r2"], "regions": [[], ["EU"]]}
    validated = prevalidate(rules_relation(backend_name, data), metadata)
    assert [(w.kind, w.severity, w.rule_uuids) for w in validated.warnings] == [("empty_membership_set", "warning", ("r1",))]


def test_missing_uuid_row_evidence_has_no_uuid(backend_name):
    error = _error(backend_name, _data([None, "R1"], ["IS_NULL", "IS_NOT_NULL"]))
    finding = next(f for f in error.breaches if f.kind == "missing_uuid")
    assert finding.rule_uuids == ()


def test_null_uuid_rows_do_not_break_evidence(backend_name):
    error = _error(backend_name, _data([None, "R2", "R3"], ["BOGUS", "BAD", "IS_NULL"]))
    finding = next(f for f in error.breaches if f.kind == "invalid_presence_value")
    assert finding.rule_uuids == ("R2",)
    assert any(f.kind == "missing_uuid" for f in error.breaches)


def test_check_that_fails_to_execute_becomes_validation_check_error(backend_name, monkeypatch):
    definition = strategy_for(M.PRESENCE)

    def failing(dim, schema):
        # casting the text 'abc' to int fails at execution on both backends (verified 2026-12-10, probe on mountainash d4f96f92)
        return [Check("invalid_presence_value", "'pres' must be IS_NULL or IS_NOT_NULL", ma.col("pres").cast(int).eq(1))]

    monkeypatch.setattr(definition, "checks", failing)
    error = _error(backend_name, _data(["R1", "R1"], ["abc", "IS_NULL"]))
    kinds = [f.kind for f in error.breaches]
    assert "validation_check_error" in kinds
    assert "duplicate_uuid" in kinds  # the other checks still report
    finding = next(f for f in error.breaches if f.kind == "validation_check_error")
    assert finding.severity == "error"
    assert "invalid_presence_value" in finding.detail and "pres" in finding.detail


def test_malformed_cell_rules_are_not_reported_as_duplicates(backend_name):
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        fields=(REGION,),
        dimensions=(Dimension(dimension_name="d", context_field="region", match_strategy=M.EXACT, rule_field="c"),),
    )
    error = _error(backend_name, {"rule_id": ["a", "b", "c"], "c": ["EU", None, None]}, metadata)
    kinds = {f.kind: f for f in error.breaches}
    assert kinds["null_rule_cell"].rule_uuids == ("b", "c")
    assert "duplicate_rule" not in kinds and "conflicting_rule" not in kinds


def test_empty_set_rule_is_not_also_reported_unsatisfiable(backend_name):
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        fields=(REGION,),
        dimensions=(
            Dimension(dimension_name="regions", context_field="region", match_strategy=M.SET_MEMBERSHIP, rule_field="regions"),
            Dimension(dimension_name="exact", context_field="region", match_strategy=M.EXACT, rule_field="c"),
        ),
    )
    data = pl.DataFrame({"rule_id": ["e"], "regions": pl.Series([[]], dtype=pl.List(pl.Utf8)), "c": ["EU"]})
    validated = prevalidate(rules_relation(backend_name, data), metadata)
    assert [w.kind for w in validated.warnings] == ["empty_membership_set"]


def test_missing_scope_column_keeps_uuid_evidence(backend_name):
    data = {"rule_id": ["R1", "R2"], "pres": ["BOGUS", "IS_NULL"], "score": [1, 1]}  # METADATA declares a scope column; the data has none
    error = _error(backend_name, data)
    kinds = {f.kind: f for f in error.breaches}
    assert "missing_scope_column" in kinds
    assert kinds["invalid_presence_value"].rule_uuids == ("R1",)  # UUID evidence survives the missing scope column
    assert "duplicate_uuid" not in kinds  # identity-dependent checks are not built


def test_unsatisfiable_check_is_in_the_catalogue_and_failures_are_isolated(backend_name, monkeypatch):
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        fields=(REGION,),
        dimensions=(
            Dimension(dimension_name="d0", context_field="region", match_strategy=M.EXACT, rule_field="c0"),
            Dimension(dimension_name="d1", context_field="region", match_strategy=M.PREFIX, rule_field="c1"),
        ),
    )
    data = {"rule_id": ["R1", "R1"], "c0": ["EU-1", "EU-1"], "c1": ["EU-", "EU-"]}  # duplicate UUID reported by another check
    schema = rules_relation(backend_name, data).collect_schema(allow_execution=False)
    catalogue = pc.build_catalogue(metadata, schema, frozenset({"d0", "d1"}), True)
    assert "unsatisfiable_rule" in [rule.id for rule in catalogue.rules]

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(pc, "unsatisfiable_groups", boom)
    error = _error(backend_name, data, metadata)
    kinds = [f.kind for f in error.breaches]
    assert "validation_check_error" in kinds and "duplicate_uuid" in kinds  # the other checks still report
    finding = next(f for f in error.breaches if f.kind == "validation_check_error")
    assert "unsatisfiable_rule" in finding.detail and "boom" in finding.detail


def test_a_uuid_reported_for_a_malformed_cell_is_excluded_from_duplicate_rule(backend_name):
    amount = ContextField(
        name="amount", data_type=DataType.DECIMAL, precision=8, scale=2, rounding="half_to_even", wildcard=Decimal("-99.99")
    )
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        fields=(amount,),
        dimensions=(Dimension(dimension_name="d", context_field="amount", match_strategy=M.EXACT, rule_field="a"),),
    )
    data = {"rule_id": ["a", "a", "b"], "a": [Decimal("1.001"), Decimal("1.00"), Decimal("1.00")]}
    error = _error(backend_name, data, metadata)
    kinds = {f.kind: f for f in error.breaches}
    assert kinds["decimal_scale_exceeded"].rule_uuids == ("a",)
    assert "duplicate_rule" not in kinds and "conflicting_rule" not in kinds  # `a` is excluded from signatures entirely


def test_dimension_checks_and_signatures_need_sound_dimensions_and_identity_checks_need_identity(backend_name):
    schema = rules_relation(backend_name, _data(["R1"], ["IS_NULL"])).collect_schema(allow_execution=False)

    unsound = pc.build_catalogue(METADATA, schema, frozenset(), True)
    ids = set(unsound.meta)
    assert not {i for i in ids if i.endswith("::pres")}  # no operand or definition check of the unsound dimension
    assert {"duplicate_rule", "conflicting_rule", "unsatisfiable_rule"}.isdisjoint(ids)  # a partial signature would invent duplicates
    assert {"missing_uuid", "null_scope", "duplicate_uuid"} <= ids

    unidentified = pc.build_catalogue(METADATA, schema, frozenset({"pres"}), False)
    ids = set(unidentified.meta)
    assert {"invalid_presence_value::pres", "missing_uuid"} <= ids
    assert {"duplicate_uuid", "duplicate_rule", "conflicting_rule", "unsatisfiable_rule"}.isdisjoint(ids)
