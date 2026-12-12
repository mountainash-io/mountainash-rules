"""Prevalidation's schema pass: every schema-level finding, from metadata and the relation schema only.

The pass never executes a relation: ``schema`` comes from ``collect_schema(allow_execution=False)``.
Each schema finding kind is produced by one named check (``SCHEMA_CHECKS``); every other finding kind
belongs to a runner check (``prevalidate_checks``).  The pass also yields the per-dimension
soundness map, the one answer to "is this dimension usable", and the identity gate.
"""

from __future__ import annotations

import typing as t
from dataclasses import dataclass

from mountainash_rules.core.constants import DataType
from mountainash_rules.core.dimension import Dimension, DimensionsMetadata
from mountainash_rules.core.schema_admission import schema_admits_element, schema_admits_list, schema_admits_scalar
from mountainash_rules.core.strategies import strategy_for
from mountainash_rules.core.type_families import type_family
from mountainash_rules.decision_table.findings import Finding

Schema = t.Mapping[str, t.Any]


@dataclass(frozen=True)
class SchemaPass:
    """The outcome of the schema pass."""

    findings: tuple[Finding, ...]
    """Schema findings, unsorted."""
    sound: frozenset[str]
    """``dimension_name`` of every dimension whose strategy, rule columns and dtypes are admitted."""
    identified: bool
    """The UUID column and any declared scope column are present: identity-dependent checks may be built."""


def _error(kind: str, detail: str, uuids: tuple[t.Any, ...] = ()) -> Finding:
    return Finding(kind, "error", detail, uuids)


# -- identity and output checks -----------------------------------------------------------------


def missing_uuid_column(metadata: DimensionsMetadata, schema: Schema) -> list[Finding]:
    if metadata.uuid_column is None:
        return [_error("missing_uuid_column", "Metadata must declare uuid_column")]
    if metadata.uuid_column not in schema:
        return [_error("missing_uuid_column", f"Missing UUID column {metadata.uuid_column!r}")]
    return []


def missing_scope_column(metadata: DimensionsMetadata, schema: Schema) -> list[Finding]:
    if metadata.scope_column is not None and metadata.scope_column not in schema:
        return [_error("missing_scope_column", f"Missing scope column {metadata.scope_column!r}")]
    return []


def missing_contribution_column(metadata: DimensionsMetadata, schema: Schema) -> list[Finding]:
    return [
        _error("missing_contribution_column", f"Missing contribution column {output.contribution_column!r}")
        for output in metadata.outputs
        if output.contribution_column not in schema
    ]


def incompatible_contribution_dtype(metadata: DimensionsMetadata, schema: Schema) -> list[Finding]:
    return [
        _error(
            "incompatible_contribution_dtype",
            f"Contribution column {output.contribution_column!r} is incompatible with {output.data_type.value}",
        )
        for output in metadata.outputs
        if output.contribution_column in schema
        and not type_family(output.data_type).admits_rule_scalar(schema[output.contribution_column], timezone=output.timezone)
    ]


def output_type_conflict(metadata: DimensionsMetadata, schema: Schema) -> list[Finding]:
    types: dict[str, set[DataType]] = {}
    scopes: dict[str, set[str]] = {}
    for output in metadata.outputs:
        types.setdefault(output.output_name, set()).add(output.data_type)
        scopes.setdefault(output.output_name, set()).add(output.scope or "default")
    return [
        _error("output_type_conflict", f"Output {name!r} has incompatible types across scopes", tuple(sorted(scopes[name])))
        for name, data_types in types.items()
        if len(data_types) > 1
    ]


# -- dimension checks: strategy, rule columns and rule dtypes -----------------------------------


def _unsupported_strategy_type(dim: Dimension, schema: Schema) -> list[Finding]:
    if strategy_for(dim.match_strategy).admits(dim.field, "table"):
        return []
    return [_error("unsupported_strategy_type", f"{dim.dimension_name}: {dim.match_strategy.value} is incompatible with {dim.data_type.value}")]


def _missing_rule_column(dim: Dimension, schema: Schema) -> list[Finding]:
    return [
        _error("missing_rule_column", f"Missing rule column {column!r}")
        for column in strategy_for(dim.match_strategy).operand_columns(dim)
        if column not in schema
    ]


def _present_columns(dim: Dimension, schema: Schema, shape: str) -> list[str]:
    definition = strategy_for(dim.match_strategy)
    if definition.operand_shape(dim) != shape:
        return []
    return [column for column in definition.operand_columns(dim) if column in schema]


def _incompatible_list_dtype(dim: Dimension, schema: Schema) -> list[Finding]:
    return [
        _error("incompatible_list_dtype", f"{column!r} must be a list")
        for column in _present_columns(dim, schema, "list")
        if not schema_admits_list(schema[column], dim.field)
    ]


def _incompatible_list_element(dim: Dimension, schema: Schema) -> list[Finding]:
    return [
        _error("incompatible_list_element", f"{column!r} has incompatible element type")
        for column in _present_columns(dim, schema, "list")
        if schema_admits_list(schema[column], dim.field) and not schema_admits_element(schema[column], dim.field)
    ]


def _incompatible_rule_dtype(dim: Dimension, schema: Schema) -> list[Finding]:
    # PRESENCE (text) and OUTCOME (int8) operands are typed whatever the field's data type.
    return [
        _error("incompatible_rule_dtype", f"Rule column {column!r} is incompatible with {dim.data_type.value}")
        for column in _present_columns(dim, schema, "scalar")
        if not schema_admits_scalar(schema[column], dim.field)
    ]


_DIMENSION_CHECKS: dict[str, t.Callable[[Dimension, Schema], list[Finding]]] = {
    "unsupported_strategy_type": _unsupported_strategy_type,
    "missing_rule_column": _missing_rule_column,
    "incompatible_list_dtype": _incompatible_list_dtype,
    "incompatible_list_element": _incompatible_list_element,
    "incompatible_rule_dtype": _incompatible_rule_dtype,
}


def _over_dimensions(
    check: t.Callable[[Dimension, Schema], list[Finding]],
) -> t.Callable[[DimensionsMetadata, Schema], list[Finding]]:
    def run(metadata: DimensionsMetadata, schema: Schema) -> list[Finding]:
        return [finding for dim in metadata.dimensions for finding in check(dim, schema)]

    return run


SCHEMA_CHECKS: dict[str, t.Callable[[DimensionsMetadata, Schema], list[Finding]]] = {
    "missing_uuid_column": missing_uuid_column,
    "missing_scope_column": missing_scope_column,
    "missing_contribution_column": missing_contribution_column,
    "incompatible_contribution_dtype": incompatible_contribution_dtype,
    "output_type_conflict": output_type_conflict,
    **{kind: _over_dimensions(check) for kind, check in _DIMENSION_CHECKS.items()},
}
"""Every schema finding kind, keyed to the one check that produces it."""


def outputs_admitted(metadata: DimensionsMetadata, schema: Schema) -> bool:
    """Whether every contribution column is present and admitted and no output has conflicting types."""
    return not any(
        SCHEMA_CHECKS[kind](metadata, schema)
        for kind in ("missing_contribution_column", "incompatible_contribution_dtype", "output_type_conflict")
    )


def run_schema_pass(metadata: DimensionsMetadata, schema: Schema) -> SchemaPass:
    """Every schema finding, the soundness map and the identity gate.  Executes nothing."""
    findings = tuple(finding for check in SCHEMA_CHECKS.values() for finding in check(metadata, schema))
    sound = frozenset(
        dim.dimension_name
        for dim in metadata.dimensions
        if not any(check(dim, schema) for check in _DIMENSION_CHECKS.values())
    )
    identified = metadata.uuid_column in schema and (metadata.scope_column is None or metadata.scope_column in schema)
    return SchemaPass(findings, sound, identified)
