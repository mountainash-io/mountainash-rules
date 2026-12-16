"""Prevalidation's check catalogue: every non-schema finding as one named Mountainash check.

``build_catalogue`` declares the checks (a ``RowRule`` per row-level breach, a ``RelationRule`` per
grouped one), ``run_catalogue`` runs them all in one unkeyed ``ValidationRunner`` run and maps each
failing check back to ``Finding``s, and ``suppress`` drops the findings a malformed or empty-set rule
already explains.  Keyed identity is not used: it would add the runner's own null-key and
duplicate-key queries, which duplicate the ``missing_uuid`` and ``duplicate_uuid`` checks here.

A check that cannot execute (a backend error inside it, or while building its plan) becomes a blocking
``validation_check_error`` naming the check (D7); every other check still reports.
"""

from __future__ import annotations

import logging
import typing as t
from dataclasses import dataclass, replace

import mountainash.expressions as ma
from mountainash.expressions import BaseExpressionAPI
from mountainash.relations import relation
from mountainash.validation import RelationRule, RowRule, ValidationRunner

from mountainash_rules.core import regions
from mountainash_rules.core.dimension import Dimension, DimensionsMetadata
from mountainash_rules.core.strategies import strategy_for
from mountainash_rules.core.type_families import type_family
from mountainash_rules.decision_table.findings import Finding
from mountainash_rules.decision_table.prevalidate_schema import outputs_admitted

logger = logging.getLogger("mountainash.relations.execution")

MALFORMED_KINDS = frozenset(
    {
        "null_rule_cell",
        "null_list_element",
        "invalid_presence_value",
        "invalid_outcome_value",
        "unmapped_truthy_value",
        "mixed_wildcard_set",
        "decimal_scale_exceeded",
    }
)
"""Finding kinds that mean a rule's cell is malformed: its signature and region are not meaningful."""

_SCOPE = "__scope"
_UUID = "__uuid"
_RUNNER_SEVERITY = {"error": "blocking", "warning": "warning"}


@dataclass(frozen=True)
class CheckMeta:
    """What a check's runner id maps back to: the public finding and how its evidence groups."""

    kind: str
    """The public ``Finding.kind``."""
    detail: str
    """May use ``{scope}``, ``{values}`` (row checks) and any ``group_key`` column name (relation checks)."""
    severity: t.Literal["error", "warning"]
    group_key: tuple[str, ...] = ()
    """Relation checks: evidence columns whose values define one ``Finding``."""
    evidence_column: str | None = None
    """Row checks: the scalar column whose offending values fill ``{values}``."""
    column: str | None = None
    """The rule column the check reads, for the ``validation_check_error`` detail."""
    context_field: str | None = None
    """Empty-set warnings: the context field whose rule the warning explains."""


@dataclass(frozen=True)
class Catalogue:
    """The runner checks of one prevalidation and what each maps back to."""

    rules: tuple[RowRule | RelationRule, ...]
    meta: t.Mapping[str, CheckMeta]
    """Keyed by the unique check id."""


@dataclass(frozen=True)
class Evidence:
    """One finding, with the check that produced it and (relation checks) its evidence row."""

    finding: Finding
    meta: CheckMeta
    row: t.Mapping[str, t.Any] | None = None


def _uuids(values: t.Iterable[t.Any]) -> tuple[t.Any, ...]:
    return tuple(sorted({value for value in values if value is not None}, key=repr))


def _freeze(value: t.Any) -> t.Any:
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, dict):
        return tuple(sorted((key, _freeze(item)) for key, item in value.items()))
    return value


class _Builder:
    """Collects the checks of a catalogue under unique ids."""

    def __init__(self, identity_fields: list[str]):
        self.identity_fields = identity_fields
        self.rules: list[RowRule | RelationRule] = []
        self.meta: dict[str, CheckMeta] = {}
        self.malformed: list[BaseExpressionAPI] = []

    def _unique(self, check_id: str, tag: str) -> str:
        if check_id in self.meta:
            check_id = f"{check_id}#{tag}"
        base, count = check_id, 1
        while check_id in self.meta:
            count += 1
            check_id = f"{base}.{count}"
        return check_id

    def row(
        self,
        kind: str,
        detail: str,
        invalid: BaseExpressionAPI,
        *,
        column: str | None = None,
        severity: t.Literal["error", "warning"] = "error",
        evidence_column: str | None = None,
        context_field: str | None = None,
        tag: str = "",
    ) -> None:
        """A row check: ``invalid`` is true on a failing row (its UUID and scope are the evidence)."""
        check_id = self._unique(kind if column is None else f"{kind}::{column}", tag)
        fields = list(dict.fromkeys([*self.identity_fields, *([evidence_column] if evidence_column else [])]))
        invalid = invalid.fill_null(False)
        # A RowRule passes where its expression is true. Mountainash #436: ``~invalid`` is not used because on
        # Ibis-DuckDB the runner's outcome column reads a NOT-rooted rule as unknown on every row; a CASE does not.
        passes = ma.when(invalid).then(ma.lit(False)).otherwise(ma.lit(True))
        self.rules.append(RowRule(id=check_id, expr=passes, fields=fields or None, severity=_RUNNER_SEVERITY[severity]))
        self.meta[check_id] = CheckMeta(kind, detail, severity, evidence_column=evidence_column, column=column, context_field=context_field)
        if kind in MALFORMED_KINDS:
            self.malformed.append(invalid)

    def relation(self, check_id: str, plan: t.Callable[[t.Any], t.Any], meta: CheckMeta) -> None:
        """A relation check: ``plan`` returns the failing evidence rows."""
        self.rules.append(RelationRule(id=check_id, plan=plan, severity=_RUNNER_SEVERITY[meta.severity]))
        self.meta[check_id] = meta


def _scope_expression(metadata: DimensionsMetadata) -> BaseExpressionAPI:
    return ma.lit("default") if metadata.scope_column is None else ma.col(metadata.scope_column)


def _identity_column(metadata: DimensionsMetadata) -> str:
    """The declared rule identity column; identity-dependent checks are built only once the gate passed."""
    column = metadata.uuid_column
    assert column is not None, "identity-dependent checks require a declared uuid_column"
    return column


def _declared_scopes(metadata: DimensionsMetadata) -> list[str]:
    return sorted({output.scope or "default" for output in metadata.outputs} or {"default"})


def _cross_cutting(builder: _Builder, metadata: DimensionsMetadata, schema: t.Mapping[str, t.Any]) -> None:
    uuid_column = metadata.uuid_column
    if uuid_column is not None and uuid_column in schema:
        builder.row("missing_uuid", "Rule UUID is absent or null", ma.col(uuid_column).is_null())
    scope_column = metadata.scope_column
    if scope_column is not None and scope_column in schema:
        scope = ma.col(scope_column)
        builder.row("null_scope", "Rule scope is null", scope.is_null())
        builder.row("undeclared_scope", "Rule scope is undeclared", ~scope.is_in(_declared_scopes(metadata)))
    for output in metadata.outputs:
        column = output.contribution_column
        if column not in schema:
            continue
        null = ma.col(column).is_null()
        if scope_column is not None and scope_column in schema:
            null = null & ma.col(scope_column).eq(output.scope or "default")
        builder.row("null_contribution", f"{column!r} is null", null, column=column, tag=output.scope or "default")


def _dimension_checks(
    builder: _Builder, dim: Dimension, schema: t.Mapping[str, t.Any], *, identified: bool
) -> None:
    definition = strategy_for(dim.match_strategy)
    columns = definition.operand_columns(dim)
    if not (dim.field.wildcard_declared and dim.field.wildcard is None):
        for column in columns:
            builder.row(
                "null_rule_cell",
                f"{column!r} is null without a null wildcard",
                ma.col(column).is_null(),
                column=column,
                tag=dim.dimension_name,
            )
    for check in definition.checks(dim, schema):
        read = check.evidence_column or (columns[0] if columns else None)
        if check.severity == "warning":
            if identified:  # a warning's evidence is the rule UUID
                builder.row(
                    check.kind,
                    check.detail,
                    check.invalid_expr,
                    column=read,
                    severity="warning",
                    context_field=dim.context_field,
                    tag=dim.dimension_name,
                )
            continue
        builder.row(
            check.kind,
            check.detail,
            check.invalid_expr,
            column=read,
            evidence_column=check.evidence_column,
            tag=dim.dimension_name,
        )


class _MalformedRules:
    """The UUIDs of rules with a malformed cell, read once and shared by the signature plans (spec §2.3).

    Whole UUIDs are removed from a signature relation, not single rows, so duplicate and conflict
    qualification is recomputed over the remaining rows.  The read is one fetch of the OR of every
    malformed check.  A malformed check that cannot execute reports itself as a
    ``validation_check_error``; it must not take the signature checks down with it, so when the combined
    read fails each check is read on its own and the failing ones contribute nothing.
    """

    def __init__(self, invalid: list[BaseExpressionAPI], uuid_column: str):
        self._invalid = invalid
        self._uuid_column = uuid_column
        self._uuids: list[t.Any] | None = None

    def _read(self, relation: t.Any, invalid: list[BaseExpressionAPI]) -> set[t.Any]:
        any_invalid = invalid[0]
        for expr in invalid[1:]:
            any_invalid = any_invalid | expr  # type: ignore[operator]  # Mountainash #455
        rows = relation.filter(any_invalid).select(self._uuid_column).to_dicts()
        return {row[self._uuid_column] for row in rows} - {None}

    def uuids(self, relation: t.Any) -> list[t.Any]:
        if self._uuids is None:
            found: set[t.Any] = set()
            if self._invalid:
                try:
                    found = self._read(relation, self._invalid)
                except Exception:  # noqa: BLE001 - the failing check reports itself (D7)
                    for expr in self._invalid:
                        try:
                            found |= self._read(relation, [expr])
                        except Exception:  # noqa: BLE001, S112
                            continue
            self._uuids = sorted(found, key=repr)
        return self._uuids

    def without(self, relation: t.Any) -> t.Any:
        """``relation`` without any row of a malformed rule (rows with a null UUID stay)."""
        uuids = self.uuids(relation)
        if not uuids:
            return relation
        return relation.filter((~ma.col(self._uuid_column).is_in(uuids)).fill_null(True))


def _duplicate_uuid_plan(metadata: DimensionsMetadata) -> t.Callable[[t.Any], t.Any]:
    def plan(relation: t.Any) -> t.Any:
        return (
            relation.select(_scope_expression(metadata).alias(_SCOPE), ma.col(_identity_column(metadata)).alias(_UUID))
            .group_by(_SCOPE, _UUID)
            .agg(ma.count_records().alias("__n"))
            .filter(ma.col(_UUID).is_not_null() & ma.col("__n").gt(1))
        )

    return plan


def _signature_columns(
    metadata: DimensionsMetadata, schema: t.Mapping[str, t.Any]
) -> tuple[list[BaseExpressionAPI], list[str], list[str]]:
    """``(columns, condition keys, output keys)``: the normalized signature of one rule row."""
    scope = _scope_expression(metadata)
    columns = [scope.alias(_SCOPE), ma.col(_identity_column(metadata)).alias(_UUID)]
    condition_keys = [_SCOPE]
    for index, dim in enumerate(metadata.dimensions):
        for endpoint, (wildcard, missing, payload) in enumerate(strategy_for(dim.match_strategy).signature(dim, schema)):
            names = [f"__pv_condition_{index}_{endpoint}_{part}" for part in ("wildcard", "missing", "payload")]
            columns.extend(expr.alias(name) for expr, name in zip((wildcard, missing, payload), names, strict=True))
            condition_keys.extend(names)
    output_keys = []
    for index, output in enumerate(metadata.outputs):
        name = f"__pv_output_{index}"
        output_keys.append(name)
        family = type_family(output.data_type)
        active = scope.eq(output.scope or "default").fill_null(False)
        columns.append(
            ma.when(active)
            .then(family.signature_scalar(ma.col(output.contribution_column), output))
            .otherwise(family.signature_placeholder(output))
            .alias(name)
        )
    return columns, condition_keys, output_keys


def _duplicate_rule_plan(
    metadata: DimensionsMetadata, schema: t.Mapping[str, t.Any], malformed: _MalformedRules
) -> tuple[t.Callable[[t.Any], t.Any], tuple[str, ...]]:
    columns, condition_keys, output_keys = _signature_columns(metadata, schema)
    keys = [*condition_keys, *output_keys]

    def plan(relation: t.Any) -> t.Any:
        signatures = malformed.without(relation).select(*columns)
        groups = signatures.group_by(*keys).agg(ma.count_records().alias("__n")).filter(ma.col("__n").gt(1))
        return signatures.join(groups.select(*keys), on=keys, how="inner").select(*keys, _UUID)

    return plan, tuple(keys)


def _conflicting_rule_plan(
    metadata: DimensionsMetadata, schema: t.Mapping[str, t.Any], malformed: _MalformedRules
) -> tuple[t.Callable[[t.Any], t.Any], tuple[str, ...]]:
    columns, condition_keys, output_keys = _signature_columns(metadata, schema)

    def plan(relation: t.Any) -> t.Any:
        signatures = malformed.without(relation).select(*columns)
        outputs = signatures.group_by(*condition_keys, *output_keys).agg(ma.count_records().alias("__n"))
        groups = outputs.group_by(*condition_keys).agg(ma.count_records().alias("__outputs")).filter(ma.col("__outputs").gt(1))
        return signatures.join(groups.select(*condition_keys), on=condition_keys, how="inner").select(*condition_keys, _UUID)

    return plan, tuple(condition_keys)


_NO_REGION = (ValueError, TypeError, ArithmeticError, AttributeError)
"""Errors a malformed authored cell can raise while its region is built; such a cell is ``Unknown``, never a finding."""


def _empty_reason(
    dims: list[Dimension], cells: list[tuple[t.Any, ...]], view: regions.FamilyView
) -> str | None:
    """Why the conditions on one context field cannot all hold, or ``None`` when they can or cannot be decided."""
    found: list[regions.Region] = []
    for dim, cell in zip(dims, cells, strict=True):
        try:
            found.append(strategy_for(dim.match_strategy).region(dim, cell, "table"))
        except _NO_REGION:
            found.append(regions.Unknown())
    if regions.is_empty(regions.intersect(found, view), view) is not True:
        return None
    null = any(isinstance(region, regions.Null) for region in found)
    presence = (regions.Null, regions.NotNull, regions.Everything)  # presence tests are not concrete conditions
    concrete = any(not isinstance(region, presence) for region in found)
    return "both null and concrete" if null and concrete else "conflicting conditions"


def unsatisfiable_groups(
    rows: t.Iterable[t.Mapping[str, t.Any]], dims: t.Sequence[Dimension]
) -> list[tuple[str, str, set[tuple[t.Any, t.Any]]]]:
    """``(context field, reason, {(scope, uuid), ...})`` for rules whose conditions on a field cannot all hold.

    ``rows`` carry the scope and UUID (``__scope``, ``__uuid``) and every operand column of ``dims``.  Rules
    are compared by the null-safe tuple of their authored cells on the field (``None`` equals ``None``), so
    each distinct tuple is decided once and every rule sharing it is reported.  The decision is the
    intersection of the table-role regions of the strategy definitions; ``Unknown`` is never reported.
    """
    by_field: dict[str, list[Dimension]] = {}
    for dim in dims:
        by_field.setdefault(dim.context_field, []).append(dim)
    rows = list(rows)
    found: list[tuple[str, str, set[tuple[t.Any, t.Any]]]] = []
    for field, field_dims in by_field.items():
        columns = [strategy_for(dim.match_strategy).operand_columns(dim) for dim in field_dims]
        view = regions.family_view(field_dims[0].field)
        reasons: dict[t.Any, str | None] = {}
        failing: dict[str, set[tuple[t.Any, t.Any]]] = {}
        for row in rows:
            cells = [tuple(row[column] for column in names) for names in columns]
            key = _freeze(cells)
            if key not in reasons:
                reasons[key] = _empty_reason(field_dims, cells, view)
            if (reason := reasons[key]) is not None:
                failing.setdefault(reason, set()).add((row[_SCOPE], row[_UUID]))
        found.extend((field, reason, rules) for reason, rules in failing.items())
    return found


def _unsatisfiable_plan(metadata: DimensionsMetadata, dims: list[Dimension]) -> t.Callable[[t.Any], t.Any]:
    operand_columns = list(
        dict.fromkeys(column for dim in dims for column in strategy_for(dim.match_strategy).operand_columns(dim))
    )

    def plan(source: t.Any) -> t.Any:
        rows = (
            source.filter(ma.col(_identity_column(metadata)).is_not_null())
            .select(
                _scope_expression(metadata).alias(_SCOPE),
                ma.col(_identity_column(metadata)).alias(_UUID),
                *(ma.col(column) for column in operand_columns),
            )
            .to_dicts()
        )
        evidence = [
            (field, reason, scope, uuid)
            for field, reason, rules in unsatisfiable_groups(rows, dims)
            for scope, uuid in sorted(rules, key=repr)
        ]
        group, reason, scope, uuid = (list(column) for column in zip(*evidence, strict=True)) if evidence else ([], [], [], [])
        return relation({"__group": group, "__reason": reason, _SCOPE: scope, _UUID: uuid})

    return plan


def build_catalogue(
    metadata: DimensionsMetadata, schema: t.Mapping[str, t.Any], sound: frozenset[str], identified: bool
) -> Catalogue:
    """The checks of one prevalidation.

    Dimension checks are built only for sound dimensions.  The identity-dependent checks (duplicates,
    signatures, warnings) are built only when ``identified``; duplicate and conflict signatures also need
    every dimension and output admitted, since a signature over a subset would report false duplicates.
    """
    builder = _Builder([column for column in (metadata.uuid_column, metadata.scope_column) if column is not None and column in schema])
    _cross_cutting(builder, metadata, schema)
    dims = [dim for dim in metadata.dimensions if dim.dimension_name in sound]
    for dim in dims:
        _dimension_checks(builder, dim, schema, identified=identified)
    if identified:
        builder.relation(
            "duplicate_uuid",
            _duplicate_uuid_plan(metadata),
            CheckMeta("duplicate_uuid", "Duplicate UUID in scope {scope!r}", "error", group_key=(_SCOPE, _UUID)),
        )
        if len(dims) == len(metadata.dimensions) and outputs_admitted(metadata, schema):
            malformed = _MalformedRules(builder.malformed, _identity_column(metadata))
            plan, keys = _duplicate_rule_plan(metadata, schema, malformed)
            builder.relation(
                "duplicate_rule",
                plan,
                CheckMeta("duplicate_rule", "Duplicate normalized rule in scope {scope!r}", "error", group_key=keys),
            )
            if metadata.outputs:
                plan, keys = _conflicting_rule_plan(metadata, schema, malformed)
                builder.relation(
                    "conflicting_rule",
                    plan,
                    CheckMeta("conflicting_rule", "Conflicting normalized rules in scope {scope!r}", "error", group_key=keys),
                )
        if dims:  # a warning needs only its own condition columns, so any sound subset is analysed
            builder.relation(
                "unsatisfiable_rule",
                _unsatisfiable_plan(metadata, dims),
                CheckMeta("unsatisfiable_rule", "{__group!r}: {__reason}", "warning", group_key=("__group", "__reason")),
            )
    return Catalogue(tuple(builder.rules), builder.meta)


def _row_finding(meta: CheckMeta, rows: list[t.Mapping[str, t.Any]], uuid_column: str | None) -> Finding:
    detail = meta.detail
    if meta.evidence_column is not None:
        values = sorted({str(row[meta.evidence_column]) for row in rows})
        detail = detail.replace("{values}", ", ".join(f"`{value}`" for value in values))
    uuids = _uuids(row.get(uuid_column) for row in rows) if uuid_column is not None else ()
    return Finding(meta.kind, meta.severity, detail, uuids)


def _relation_findings(meta: CheckMeta, rows: list[t.Mapping[str, t.Any]]) -> list[Evidence]:
    """One finding per distinct ``group_key`` value, with the sorted UUIDs of its rows."""
    groups: dict[tuple[t.Any, ...], tuple[t.Mapping[str, t.Any], list[t.Any]]] = {}
    for row in rows:
        _, uuids = groups.setdefault(tuple(_freeze(row[key]) for key in meta.group_key), (row, []))
        uuids.append(row[_UUID])
    return [
        Evidence(
            Finding(meta.kind, meta.severity, meta.detail.format(**{**row, "scope": row.get(_SCOPE)}), _uuids(uuids)),
            meta,
            row,
        )
        for row, uuids in groups.values()
    ]


def run_catalogue(captured: t.Any, catalogue: Catalogue, uuid_column: str | None) -> list[Evidence]:
    """Run every check in one unkeyed ``ValidationRunner`` run and map each failing check to findings.

    ``captured`` is the snapshot relation; the run is observed (``ma.observe_executions``) by the runner
    and its counts are logged at DEBUG.  A check that errored becomes a ``validation_check_error``.
    """
    if not catalogue.rules:
        return []
    result = ValidationRunner().validate_relation(
        captured, list(catalogue.rules), identity=None, allow_imperfect_key=True, fail_fast=False
    )
    logger.debug("prevalidate check run executions: %s", dict(result.execution_counts))
    cases: dict[str, list[t.Mapping[str, t.Any]]] = {}
    for case in result.failure_cases.to_dicts():
        cases.setdefault(case["check_id"], []).append(case["row"] or {})
    found: list[Evidence] = []
    for summary in result.check_summaries.to_dicts():
        status, check_id = summary["status"], summary["check_id"]
        if status not in ("failed", "error"):
            continue
        meta = catalogue.meta[check_id]
        if status == "error":
            where = f" on {meta.column!r}" if meta.column is not None else ""
            detail = f"{meta.kind} check{where} failed to execute: {str(summary['error']).strip()}"
            found.append(Evidence(Finding("validation_check_error", "error", detail, ()), meta))
        elif meta.group_key:
            found.extend(_relation_findings(meta, cases.get(check_id, [])))
        else:
            found.append(Evidence(_row_finding(meta, cases.get(check_id, []), uuid_column), meta))
    return found


def suppress(evidence: list[Evidence]) -> list[Finding]:
    """Drop the ``unsatisfiable_rule`` evidence an earlier finding already explains.

    A UUID reported for a malformed cell cannot be bound, and a rule reported as an empty set on a
    context field is not also reported unsatisfiable on that field.  (Duplicate and conflict signatures
    exclude malformed rules in their own plans.)
    """
    blocked = {uuid for item in evidence if item.meta.kind in MALFORMED_KINDS for uuid in item.finding.rule_uuids}
    covered: dict[str, set[t.Any]] = {}
    for item in evidence:
        if item.meta.context_field is not None:
            covered.setdefault(item.meta.context_field, set()).update(item.finding.rule_uuids)
    findings = []
    for item in evidence:
        finding = item.finding
        if finding.kind == "unsatisfiable_rule":
            assert item.row is not None, "unsatisfiable_rule evidence is a relation check row"
            explained = blocked | covered.get(item.row["__group"], set())
            uuids = tuple(uuid for uuid in finding.rule_uuids if uuid not in explained)
            if not uuids:
                continue
            finding = replace(finding, rule_uuids=uuids)
        findings.append(finding)
    return findings
