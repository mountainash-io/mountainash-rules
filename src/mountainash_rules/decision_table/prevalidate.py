"""Capture and validate authored DecisionTable rules before construction."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import mountainash.expressions as ma
from mountainash.core.dtypes import ListDtype, dtype_family

from mountainash_rules.core.constants import DataType
from mountainash_rules.core.dimension import ContextField, Dimension, DimensionsMetadata
from mountainash_rules.core.type_families import type_family
from mountainash_rules.core.strategies import strategy_for
from mountainash_rules.decision_table.fields import BOUND_SCOPE, BOUND_UUID, SOURCE_UUID
from mountainash_rules.decision_table.strategies import unsatisfiable_rules


@dataclass(frozen=True, order=True)
class Finding:
    """One deterministic authored-data contract finding."""

    kind: str
    severity: Literal["error", "warning"]
    detail: str
    rule_uuids: tuple[Any, ...] = ()


class DataContractError(ValueError):
    """All blocking rule-data breaches and concurrently discovered warnings."""

    def __init__(self, breaches: tuple[Finding, ...], warnings: tuple[Finding, ...]):
        self.breaches = breaches
        self.warnings = warnings
        super().__init__(f"{len(breaches)} decision-table data-contract breach(es)")


@dataclass(frozen=True)
class ValidatedRules:
    """The captured source relation and immutable validation result."""

    rules: Any
    source_metadata: DimensionsMetadata
    warnings: tuple[Finding, ...]


def _sorted_findings(findings: list[Finding]) -> tuple[Finding, ...]:
    return tuple(sorted(findings, key=lambda finding: (finding.kind, finding.detail, finding.rule_uuids)))


def _uuids(values: list[Any]) -> tuple[Any, ...]:
    return tuple(sorted(set(value for value in values if value is not None), key=repr))


def _declared_scopes(metadata: DimensionsMetadata) -> set[str]:
    scopes = {output.scope or "default" for output in metadata.outputs}
    return scopes or {"default"}


def _schema_type_compatible(dtype: Any, field: ContextField, is_set: bool) -> bool:
    """Cheap schema admission for empty relations; values receive full checking."""
    family = dtype_family(dtype)
    if field.wildcard_declared and field.wildcard is None and "null" in str(family).lower():
        return True
    if is_set:
        # List descriptors differ among supported backends but expose a stable
        # family name; values are still inspected below when rows exist.
        return "list" in str(family).lower() or "array" in str(family).lower()
    return type_family(field.data_type).admits_rule_scalar(dtype, timezone=field.timezone)


def _list_element_schema_compatible(dtype: Any, field: ContextField) -> bool:
    """Check a concrete list element descriptor without materializing rows."""
    if not isinstance(dtype, ListDtype):
        return False
    return type_family(field.data_type).admits_rule_element(dtype.element, field)


def _dimension_findings(dim: Dimension, schema: dict[str, Any]) -> list[Finding]:
    """Schema-level breaches of one dimension's strategy, rule columns and rule dtypes."""
    errors: list[Finding] = []
    definition = strategy_for(dim.match_strategy)
    if not definition.admits(dim.field, "table"):
        errors.append(Finding("unsupported_strategy_type", "error", f"{dim.dimension_name}: {dim.match_strategy.value} is incompatible with {dim.data_type.value}", ()))
    shape = definition.operand_shape(dim)
    for column in definition.operand_columns(dim):
        is_set = shape == "list"
        if column not in schema:
            errors.append(Finding("missing_rule_column", "error", f"Missing rule column {column!r}", ()))
        elif is_set and not _schema_type_compatible(schema[column], dim.field, True):
            errors.append(Finding("incompatible_list_dtype", "error", f"{column!r} must be a list", ()))
        elif is_set and not _list_element_schema_compatible(schema[column], dim.field):
            errors.append(Finding("incompatible_list_element", "error", f"{column!r} has incompatible element type", ()))
        elif shape not in ("text", "int8") and not _schema_type_compatible(schema[column], dim.field, is_set):
            errors.append(Finding("incompatible_rule_dtype", "error", f"Rule column {column!r} is incompatible with {dim.data_type.value}", ()))
    return errors


def _add_schema_findings(metadata: DimensionsMetadata, schema: dict[str, Any], errors: list[Finding]) -> None:
    if metadata.uuid_column is None:
        errors.append(Finding("missing_uuid_column", "error", "Metadata must declare uuid_column", ()))
    elif metadata.uuid_column not in schema:
        errors.append(Finding("missing_uuid_column", "error", f"Missing UUID column {metadata.uuid_column!r}", ()))
    if metadata.scope_column is not None and metadata.scope_column not in schema:
        errors.append(Finding("missing_scope_column", "error", f"Missing scope column {metadata.scope_column!r}", ()))
    for dim in metadata.dimensions:
        errors.extend(_dimension_findings(dim, schema))
    for output in metadata.outputs:
        if output.contribution_column not in schema:
            errors.append(Finding("missing_contribution_column", "error", f"Missing contribution column {output.contribution_column!r}", ()))
        elif not type_family(output.data_type).admits_rule_scalar(schema[output.contribution_column], timezone=output.timezone):
            errors.append(Finding(
                "incompatible_contribution_dtype",
                "error",
                f"Contribution column {output.contribution_column!r} is incompatible with {output.data_type.value}",
                (),
            ))
    types: dict[str, set[DataType]] = {}
    scopes: dict[str, set[str]] = {}
    for output in metadata.outputs:
        types.setdefault(output.output_name, set()).add(output.data_type)
        scopes.setdefault(output.output_name, set()).add(output.scope or "default")
    for name, data_types in types.items():
        if len(data_types) > 1:
            errors.append(Finding("output_type_conflict", "error", f"Output {name!r} has incompatible types across scopes", tuple(sorted(scopes[name]))))


def _signature_columns_available(schema: dict[str, Any], metadata: DimensionsMetadata) -> bool:
    if metadata.uuid_column is None or metadata.uuid_column not in schema:
        return False
    if metadata.scope_column is not None and metadata.scope_column not in schema:
        return False
    output_types: dict[str, set[DataType]] = {}
    for output in metadata.outputs:
        output_types.setdefault(output.output_name, set()).add(output.data_type)
        if (
            output.contribution_column not in schema
            or not type_family(output.data_type).admits_rule_scalar(
                schema[output.contribution_column],
                timezone=output.timezone,
            )
        ):
            return False
    if any(len(types) > 1 for types in output_types.values()):
        return False
    for dim in metadata.dimensions:
        definition = strategy_for(dim.match_strategy)
        shape = definition.operand_shape(dim)
        columns = definition.operand_columns(dim)
        if any(column is None or column not in schema for column in columns):
            return False
        if shape == "list" and not _list_element_schema_compatible(schema[dim.resolved_rule_field], dim.field):
            return False
        if shape == "scalar" and any(
            not _schema_type_compatible(schema[column], dim.field, False)
            and "null" not in str(dtype_family(schema[column])).lower()
            for column in columns
        ):
            return False
    return True


def _signature_findings(
    evidence: Any,
    keys: list[str],
    uuid_column: str,
    kind: str,
    detail: str,
    errors: list[Finding],
) -> None:
    def freeze(value: Any) -> Any:
        if isinstance(value, list):
            return tuple(freeze(item) for item in value)
        if isinstance(value, dict):
            return tuple(sorted((key, freeze(item)) for key, item in value.items()))
        return value

    grouped: dict[tuple[Any, ...], list[Any]] = {}
    for row in evidence.select(*keys, uuid_column).to_dicts():
        grouped.setdefault(tuple(freeze(row[key]) for key in keys), []).append(row[uuid_column])
    for group, uuids in grouped.items():
        errors.append(Finding(kind, "error", detail.format(scope=group[0]), _uuids(uuids)))


def _signatures(relation: Any, metadata: DimensionsMetadata, errors: list[Finding], malformed: set[Any]) -> None:
    """Diagnose duplicate and conflicting signatures without materializing authored rows.

    Rules reported for a malformed cell (``malformed`` UUIDs) are dropped before grouping, all of their
    rows included, so duplicate and conflict qualification is recomputed over the remaining rows.
    """
    schema = relation.collect_schema(allow_execution=False)
    if not _signature_columns_available(schema, metadata):
        return
    if malformed:
        relation = relation.filter((~ma.col(metadata.uuid_column).is_in(sorted(malformed, key=repr))).fill_null(True))

    scope_name = "__pv_signature_scope"
    uuid_name = "__pv_signature_uuid"
    scope = ma.lit("default") if metadata.scope_column is None else ma.col(metadata.scope_column)
    columns = [scope.alias(scope_name), ma.col(metadata.uuid_column).alias(uuid_name)]
    condition_keys = [scope_name]
    for index, dim in enumerate(metadata.dimensions):
        for endpoint, (wildcard, missing, payload) in enumerate(strategy_for(dim.match_strategy).signature(dim, schema)):
            wildcard_name = f"__pv_condition_{index}_{endpoint}_wildcard"
            missing_name = f"__pv_condition_{index}_{endpoint}_missing"
            payload_name = f"__pv_condition_{index}_{endpoint}"
            columns.extend(
                [
                    wildcard.alias(wildcard_name),
                    missing.alias(missing_name),
                    payload.alias(payload_name),
                ]
            )
            condition_keys.extend([wildcard_name, missing_name, payload_name])

    output_keys = []
    for index, output in enumerate(metadata.outputs):
        name = f"__pv_output_{index}"
        output_keys.append(name)
        active = scope.eq(output.scope or "default").fill_null(False)
        columns.append(
            ma.when(active)
            .then(type_family(output.data_type).signature_scalar(ma.col(output.contribution_column), output))
            .otherwise(type_family(output.data_type).signature_placeholder(output))
            .alias(name)
        )
    signatures = relation.select(*columns)
    duplicate_keys = [*condition_keys, *output_keys]
    duplicate_groups = (
        signatures.group_by(*duplicate_keys)
        .agg(ma.count_records().alias("__pv_count"))
        .filter(ma.col("__pv_count").gt(1))
    )
    duplicate_rows = signatures.join(
        duplicate_groups.select(*duplicate_keys),
        on=duplicate_keys,
        how="inner",
    )
    _signature_findings(
        duplicate_rows,
        duplicate_keys,
        uuid_name,
        "duplicate_rule",
        "Duplicate normalized rule in scope {scope!r}",
        errors,
    )
    if not output_keys:
        return

    output_groups = signatures.group_by(*duplicate_keys).agg(
        ma.count_records().alias("__pv_count")
    )
    conflict_groups = (
        output_groups.group_by(*condition_keys)
        .agg(ma.count_records().alias("__pv_output_count"))
        .filter(ma.col("__pv_output_count").gt(1))
    )
    conflict_rows = signatures.join(
        conflict_groups.select(*condition_keys),
        on=condition_keys,
        how="inner",
    )
    _signature_findings(
        conflict_rows,
        condition_keys,
        uuid_name,
        "conflicting_rule",
        "Conflicting normalized rules in scope {scope!r}",
        errors,
    )

def _relation_finding(
    relation: Any,
    predicate: Any,
    kind: str,
    detail: str,
    uuid_column: str | None,
    evidence_column: str | None = None,
) -> Finding | None:
    """Materialize only UUID evidence (and offending scalar values, when named) for one invalidity predicate."""
    selected = relation.filter(predicate)
    if selected.count_rows() == 0:
        return None
    if evidence_column is not None:
        values = sorted({str(row[evidence_column]) for row in selected.select(evidence_column).to_dicts()})
        detail = detail.replace("{values}", ", ".join(f"`{value}`" for value in values))
    if uuid_column is None or uuid_column not in selected.columns:
        return Finding(kind, "error", detail, ())
    return Finding(
        kind,
        "error",
        detail,
        _uuids([row[uuid_column] for row in selected.select(uuid_column).to_dicts()]),
    )


def _relation_value_findings(
    relation: Any,
    metadata: DimensionsMetadata,
    errors: list[Finding],
) -> None:
    """Extract scalar invalidity through relation predicates, never source rows."""
    uuid_column = metadata.uuid_column
    if uuid_column is not None and uuid_column in relation.columns:
        finding = _relation_finding(
            relation, ma.col(uuid_column).is_null(), "missing_uuid", "Rule UUID is absent or null", uuid_column
        )
        if finding:
            errors.append(finding)
    if metadata.scope_column is not None and metadata.scope_column in relation.columns:
        scope = ma.col(metadata.scope_column)
        for kind, predicate, detail in (
            ("null_scope", scope.is_null(), "Rule scope is null"),
            ("undeclared_scope", ~scope.is_in(list(_declared_scopes(metadata))), "Rule scope is undeclared"),
        ):
            finding = _relation_finding(relation, predicate.fill_null(False), kind, detail, uuid_column)
            if finding:
                errors.append(finding)
    for output in metadata.outputs:
        column = output.contribution_column
        if column not in relation.columns:
            continue
        scope = output.scope or "default"
        predicate = ma.col(column).is_null()
        if metadata.scope_column is not None and metadata.scope_column in relation.columns:
            predicate = predicate & ma.col(metadata.scope_column).eq(scope)
        finding = _relation_finding(
            relation,
            predicate.fill_null(False),
            "null_contribution",
            f"{column!r} is null",
            uuid_column,
        )
        if finding:
            errors.append(finding)
    schema = relation.collect_schema(allow_execution=False)
    for dim in metadata.dimensions:
        definition = strategy_for(dim.match_strategy)
        columns = definition.operand_columns(dim)
        for column in columns:
            if column not in relation.columns:
                continue
            if not (dim.field.wildcard_declared and dim.field.wildcard is None):
                finding = _relation_finding(relation, ma.col(column).is_null(), "null_rule_cell", f"{column!r} is null without a null wildcard", uuid_column)
                if finding:
                    errors.append(finding)
        if any(column not in relation.columns for column in columns):
            continue
        for check in definition.checks(dim, schema):
            if check.severity != "blocking":
                continue
            finding = _relation_finding(relation, check.invalid_expr, check.kind, check.detail, uuid_column, check.evidence_column)
            if finding:
                errors.append(finding)


_CELL_BREACHES = frozenset({
    "null_rule_cell", "unmapped_truthy_value", "invalid_presence_value", "invalid_outcome_value",
    "null_list_element", "mixed_wildcard_set", "decimal_scale_exceeded",
})


def _empty_set_findings(
    relation: Any, metadata: DimensionsMetadata, dimensions: list[Dimension]
) -> tuple[list[Finding], dict[str, set[Any]]]:
    """Warnings for empty set rules, and the rules each context field already explains."""
    uuid_column = metadata.uuid_column
    schema = relation.collect_schema(allow_execution=False)
    findings: list[Finding] = []
    covered: dict[str, set[Any]] = {}
    for dim in dimensions:
        for check in strategy_for(dim.match_strategy).checks(dim, schema):
            if check.severity != "warning":
                continue
            empty = relation.filter(check.invalid_expr)
            uuids = _uuids([row[uuid_column] for row in empty.select(uuid_column).to_dicts()])
            if uuids:
                findings.append(Finding(check.kind, "warning", check.detail, uuids))
                covered.setdefault(dim.context_field, set()).update(uuids)
    return findings, covered


def _unsatisfiable_findings(
    relation: Any,
    metadata: DimensionsMetadata,
    dimensions: list[Dimension],
    blocked: set[Any],
    covered: dict[str, set[Any]],
) -> list[Finding]:
    """Warnings for rules whose conditions cannot all hold, from the shared family coverage.

    Rules with a malformed rule cell cannot be bound; they are reported as breaches instead.
    A rule already reported as an empty set on the same field is not reported twice.
    """
    uuid_column = metadata.uuid_column
    scope = ma.lit("default") if metadata.scope_column is None else ma.col(metadata.scope_column)
    bound = relation.filter(ma.col(uuid_column).is_not_null()).with_columns(
        scope.alias(BOUND_SCOPE), ma.col(uuid_column).alias(BOUND_UUID)
    )
    findings: list[Finding] = []
    for field_name, reason, rules in unsatisfiable_rules(bound, dimensions):
        uuids = _uuids([row[SOURCE_UUID] for row in rules.select(SOURCE_UUID).to_dicts()])
        uuids = tuple(uuid for uuid in uuids if uuid not in blocked and uuid not in covered.get(field_name, ()))
        if uuids:
            findings.append(Finding("unsatisfiable_rule", "warning", f"{field_name!r}: {reason}", uuids))
    return findings


def prevalidate(rules: Any, metadata: DimensionsMetadata) -> ValidatedRules:
    """Capture ``rules`` once, aggregate all breaches, or return owned validation."""
    captured = rules.snapshot()
    copied_metadata = metadata.model_copy(deep=True)
    schema = captured.collect_schema(allow_execution=False)
    errors: list[Finding] = []
    _add_schema_findings(copied_metadata, schema, errors)
    _relation_value_findings(captured, copied_metadata, errors)
    # Scope-dependent checks need the declared scope column; a missing one is already a finding.
    identified = copied_metadata.uuid_column in schema and (
        copied_metadata.scope_column is None or copied_metadata.scope_column in schema
    )
    if identified:
        scoped = (
            captured.with_columns(ma.lit("default").alias("__pv_scope"))
            if copied_metadata.scope_column is None
            else captured.with_columns(ma.col(copied_metadata.scope_column).alias("__pv_scope"))
        )
        duplicate_ids = scoped.group_by("__pv_scope", copied_metadata.uuid_column).agg(
            ma.count_records().alias("__pv_n")
        ).filter(
            ma.col(copied_metadata.uuid_column).is_not_null() & ma.col("__pv_n").gt(1)
        )
        for row in duplicate_ids.select("__pv_scope", copied_metadata.uuid_column).to_dicts():
            errors.append(Finding(
                "duplicate_uuid", "error",
                f"Duplicate UUID in scope {row['__pv_scope']!r}",
                (row[copied_metadata.uuid_column],),
            ))
    blocked = {uuid for finding in errors if finding.kind in _CELL_BREACHES for uuid in finding.rule_uuids}
    _signatures(captured, copied_metadata, errors, blocked)
    warnings: list[Finding] = []
    if identified:
        # A warning needs only its own condition columns, so dimensions with schema breaches are
        # skipped while the others still report.
        sound = [dim for dim in copied_metadata.dimensions if not _dimension_findings(dim, schema)]
        empty, covered = _empty_set_findings(captured, copied_metadata, sound)
        warnings = empty + _unsatisfiable_findings(captured, copied_metadata, sound, blocked, covered)
    breaches, found_warnings = _sorted_findings(errors), _sorted_findings(warnings)
    if breaches:
        raise DataContractError(breaches, found_warnings)
    return ValidatedRules(captured, copied_metadata, found_warnings)
