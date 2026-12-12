"""The schema pass: named checks per finding kind, the soundness map and the identity gate."""

from __future__ import annotations

import mountainash as ma

from mountainash_rules.core.constants import DataType, MatchStrategy as M
from mountainash_rules.core.dimension import ContextField, Dimension, DimensionsMetadata
from mountainash_rules.decision_table.prevalidate_schema import SCHEMA_CHECKS, run_schema_pass

from tests.decision_table.construction_support import rules_relation

SCHEMA_KINDS = {
    "missing_uuid_column",
    "missing_scope_column",
    "missing_contribution_column",
    "incompatible_contribution_dtype",
    "output_type_conflict",
    "unsupported_strategy_type",
    "missing_rule_column",
    "incompatible_list_dtype",
    "incompatible_list_element",
    "incompatible_rule_dtype",
}

REGION = ContextField(name="region", data_type=DataType.STR, wildcard="*")


def _schema(backend_name, data, broken=False, **metadata_kwargs):
    dims = [Dimension(dimension_name="valid", context_field="region", match_strategy=M.EXACT, rule_field="region")]
    if broken:
        dims.append(Dimension(dimension_name="broken", context_field="region", match_strategy=M.EXACT, rule_field="absent"))
    metadata = DimensionsMetadata(fields=(REGION,), dimensions=tuple(dims), **metadata_kwargs)
    return rules_relation(backend_name, data).collect_schema(allow_execution=False), metadata


def test_every_schema_finding_kind_is_owned_by_exactly_one_check():
    assert set(SCHEMA_CHECKS) == SCHEMA_KINDS


def test_missing_uuid_column_is_a_schema_finding_and_disables_identity_checks(backend_name):
    schema, metadata = _schema(backend_name, {"region": ["EU"]}, uuid_column="rule_id")
    result = run_schema_pass(metadata, schema)
    assert [f.kind for f in result.findings] == ["missing_uuid_column"]
    assert result.identified is False


def test_soundness_map_excludes_dimensions_with_schema_breaches(backend_name):
    schema, metadata = _schema(backend_name, {"rule_id": ["r"], "region": ["EU"]}, broken=True, uuid_column="rule_id")
    result = run_schema_pass(metadata, schema)
    assert result.sound == frozenset({"valid"})
    assert [f.kind for f in result.findings] == ["missing_rule_column"]
    assert result.identified is True


def test_schema_pass_performs_no_execution(backend_name):
    schema, metadata = _schema(backend_name, {"rule_id": ["r"], "region": ["EU"]}, broken=True, uuid_column="rule_id")
    with ma.observe_executions() as obs:
        run_schema_pass(metadata, schema)
    assert sum(obs.counts.values()) == 0
