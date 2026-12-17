"""One ``StrategyDefinition`` per match strategy: the single definition of what each strategy means.

A definition is stateless and answers, for its strategy: which fields admit it (per role), how the
filter engine binds and scores it, which concrete values it matches (``region``), what row checks
and duplicate signature prevalidation derives from it, and how decision-table construction lowers
and applies it.  Definitions live in an internal registry (``strategy_for``); every
``MatchStrategy`` is registered.

This module imports only ``mountainash`` expressions and ``core`` modules, never ``decision_table``
or ``engines``.
"""

from __future__ import annotations

import re
import typing as t
from dataclasses import dataclass

import mountainash.expressions as ma
from mountainash import DecimalDtype
from mountainash.core.dtypes import ListDtype
from mountainash.expressions import BaseExpressionAPI

from mountainash_rules.core import lowering as low
from mountainash_rules.core import regions as reg
from mountainash_rules.core.constants import DataType, MatchStrategy
from mountainash_rules.core.dimension import ContextField, Dimension
from mountainash_rules.core.errors import StrategyError
from mountainash_rules.core.numeric import exact_literal, literal_dtype, same_scalar_type, typed_marker_predicate
from mountainash_rules.core.schema_admission import schema_admits_list, schema_admits_scalar
from mountainash_rules.core.set_wildcard import set_state_schema
from mountainash_rules.core.type_families import type_family

Role = t.Literal["engine", "table"]
PlanKind = t.Literal["positive", "negation", "ternary", "pattern"]
OperandShape = t.Literal["scalar", "list", "text", "int8", "none"]

PRESENCE_PREFIX = "__presence__"
"""Prefix of the companion column carrying a converted list's per-row presence."""
OUTCOME_FIELD_PREFIX = "outcome__"


def presence_column(name: str) -> str:
    """The companion column holding ``name``'s presence for each row of a converted list."""
    return f"{PRESENCE_PREFIX}{name}"


def outcome_field(column: str) -> str:
    """The context field that supplies the ternary outcome the engine compares with ``column``.

    Each int8 outcome column of ``entries`` is read by one OUTCOME dimension, whose context
    value is the caller's already computed ternary for that column.  The field is named after
    the column, never after the source field, so one source field can feed any number of
    outcome columns and never collides with the field's own value dimensions.
    """
    return f"{OUTCOME_FIELD_PREFIX}{column}"


def outcome_dimension(column: str, context_field: str) -> Dimension:
    """The engine dimension reading the stored int8 outcome ``column`` against ``context_field``."""
    return Dimension(
        dimension_name=column,
        context_field=context_field,
        rule_field=column,
        match_strategy=MatchStrategy.OUTCOME,
    )


def rule_binding_names(dim: Dimension, endpoint: str | None = None) -> tuple[str, str]:
    """Names of the bound rule value and wildcard-state columns of a dimension (endpoint)."""
    name = dim.dimension_name
    if endpoint is not None:
        return f"__rule_{endpoint}_value_{name}", f"__rule_{endpoint}_unbounded_{name}"
    return f"__rule_value_{name}", f"__rule_wildcard_{name}"


# -- operand and context references ----------------------------------------------------------


@dataclass(frozen=True)
class Endpoint:
    """One bound rule operand: its value and whether the cell is the declared wildcard."""

    value: BaseExpressionAPI
    wildcard: BaseExpressionAPI


@dataclass(frozen=True)
class ContextRef:
    """The bound context columns of one dimension."""

    value: BaseExpressionAPI
    present: BaseExpressionAPI
    supplied: BaseExpressionAPI
    null: BaseExpressionAPI
    origin: BaseExpressionAPI


def context_ref(dim: Dimension) -> ContextRef:
    """The ``__ctx_*_<dimension>`` columns bound by context binding."""
    name = dim.dimension_name
    return ContextRef(
        ma.col(f"__ctx_value_{name}"),
        ma.col(f"__ctx_present_{name}"),
        ma.col(f"__ctx_supplied_{name}"),
        ma.col(f"__ctx_null_{name}"),
        ma.col(f"__ctx_origin_{name}"),
    )


@dataclass(frozen=True)
class Check:
    """A named row check: ``invalid_expr`` is true on a failing row of the rule relation.

    ``evidence_column`` names the column whose offending scalar values a finding detail may list.
    """

    kind: str
    detail: str
    invalid_expr: BaseExpressionAPI
    severity: t.Literal["blocking", "warning"] = "blocking"
    evidence_column: str | None = None


@dataclass(frozen=True)
class PlanSpec:
    """What construction stage a needs of one dimension: grouping kind, family kind, lowered cell."""

    kind: PlanKind
    ternary: bool
    lowered: low.Region


# -- shared helpers --------------------------------------------------------------------------


def truthy_outcome(
    dim: Dimension,
    value: BaseExpressionAPI,
    *,
    context: bool = False,
    ref: ContextRef | None = None,
) -> BaseExpressionAPI:
    """Map declared source values to their ternary truthy outcomes.

    A rule value maps through the field's ``truthy`` table.  A context value additionally maps
    ``None`` when the table declares it, read from the bound ``__ctx_origin_<dimension>`` column.
    """
    ref = ref or context_ref(dim)
    outcome = ma.lit(0)
    for mapped_value, mapped_outcome in dim.field.truthy.items():
        if mapped_value is None:
            if not context:
                continue
            matches = ref.origin.eq("null")
        else:
            matches = value.eq(exact_literal(mapped_value)).fill_null(False)
            if context:
                # Inactive payloads (notably DECIMAL's safe zero) are not values.
                matches = ref.present & matches
        outcome = ma.when(matches).then(mapped_outcome).otherwise(outcome)
    return outcome


def _outcome_ternary(rule: BaseExpressionAPI, context: BaseExpressionAPI) -> BaseExpressionAPI:
    """Compare required and observed ternary outcomes."""
    return ma.when(rule.eq(ma.lit(0)) | context.eq(ma.lit(0))).then(0).when(rule.eq(context)).then(1).otherwise(-1)


def map_truthy(field: ContextField, value: t.Any) -> t.Any:
    """Rule value to its declared outcome through the field's truthy mapping."""
    if not isinstance(value, BaseExpressionAPI):
        try:
            return field.truthy[value]
        except KeyError:
            raise StrategyError(f"{value!r} has no truthy mapping on {field.name!r}") from None
    result = ma.lit(0)
    for mapped, mapped_outcome in field.truthy.items():
        if mapped is None:
            continue
        result = ma.when(value.eq(exact_literal(mapped)).fill_null(False)).then(mapped_outcome).otherwise(result)
    return result


def map_presence(value: t.Any) -> t.Any:
    """``IS_NULL`` to 1, ``IS_NOT_NULL`` to -1; the wildcard is handled by the caller."""
    if not isinstance(value, BaseExpressionAPI):
        try:
            return {"IS_NULL": 1, "IS_NOT_NULL": -1}[value]
        except KeyError:
            raise StrategyError(f"{value!r} is not IS_NULL or IS_NOT_NULL") from None
    return ma.when(value.eq("IS_NULL")).then(1).when(value.eq("IS_NOT_NULL")).then(-1).otherwise(0)


def _markers(dim: Dimension) -> list[t.Any]:
    """The rule-side wildcard markers of ``dim``: none when its rule operands are concrete."""
    if dim.concrete_rule_operands:
        return []
    return [dim.field.wildcard] if dim.field.wildcard_declared else []


def _is_marker(dim: Dimension, value: t.Any) -> bool:
    return dim.field.wildcard_declared and value == dim.field.wildcard


def _authored(dim: Dimension, value: t.Any, role: Role) -> t.Any:
    """An authored Python value as ``role`` reads it (temporal roles, DATETIME only)."""
    return type_family(dim.data_type).authored_at_role(dim.field, value, role=role)


def _points(dim: Dimension, values: t.Iterable[t.Any], role: Role) -> frozenset:
    """Point values of a region: authored values the field can actually hold.

    An engine-role DATETIME value finer than the declared unit is kept by rule binding but no
    context (truncated to the unit) can equal it, so it is not a member of the region's domain.
    """
    family = type_family(dim.data_type)
    points = set()
    for value in values:
        if value is None:
            continue
        authored = _authored(dim, value, role)
        if family.reduce(dim.field, authored) == authored:
            points.add(authored)
    return frozenset(points)


def _mixed_marker(dim: Dimension, dtype: t.Any, column: str) -> BaseExpressionAPI | None:
    """D10: a set holding the declared non-null marker together with other values."""
    marker = dim.field.wildcard
    if not dim.field.wildcard_declared or marker is None or not isinstance(dtype, ListDtype):
        return None
    if not same_scalar_type(dtype.element, literal_dtype(marker)):
        return None
    col = ma.col(column)
    return col.list.contains(exact_literal(marker)).fill_null(False) & col.list.len().gt(1)


_PLAIN_REGEX = re.compile(r"^\^?[A-Za-z0-9_ \-]*\$?$")


def _regex_test(value: str, payload: str) -> bool | None:
    """Decidable only for patterns whose meaning is identical in every backend regex flavour."""
    if not _PLAIN_REGEX.match(payload):
        return None
    return re.search(payload, value) is not None


# -- the contract ----------------------------------------------------------------------------


class StrategyDefinition:
    """Stateless definition of one match strategy (see the module docstring)."""

    name: t.ClassVar[MatchStrategy]
    plan_kind: t.ClassVar[PlanKind]
    #: the rule cell is a list
    is_set: t.ClassVar[bool] = False
    #: the source dimension is stored as an authored int8 outcome column (PRESENCE, TRUTHY, OUTCOME)
    stores_outcome: t.ClassVar[bool] = False
    #: its ternary tests the context's nullness (a required null conflicts with any concrete condition)
    tests_nullness: t.ClassVar[bool] = False
    #: application binds a context column for it (typed value, null origin)
    binds_context: t.ClassVar[bool] = False
    #: authored DECIMAL operands are read at the declared scale (finer values are a breach)
    quantises_decimal: t.ClassVar[bool] = False
    #: pattern strategies: kind registered with ``regions`` and the Python test used for it
    pattern_kind: t.ClassVar[str | None] = None
    py_pattern_test: t.ClassVar[t.Callable[[str, t.Any], bool | None] | None] = None

    # admission ---------------------------------------------------------------
    def admits(self, field: ContextField, role: Role) -> bool:
        """Whether ``field`` admits this strategy in ``role`` (the filter engine or table construction)."""
        raise NotImplementedError

    def refusal(self, field: ContextField) -> str | None:
        """Engine-role refusal message (``None`` when admitted)."""
        return None if self.admits(field, "engine") else f"{self.name.value} is incompatible with {field.data_type.value}"

    # operands ----------------------------------------------------------------
    def _endpoints(self, dim: Dimension) -> list[tuple[str | None, str]]:
        return [(None, dim.resolved_rule_field)]

    def operand_columns(self, dim: Dimension) -> tuple[str, ...]:
        """The rule columns the dimension reads, in operand order."""
        return tuple(column for _, column in self._endpoints(dim))

    def operand_shape(self, dim: Dimension) -> OperandShape:
        """The shape of the rule operand: typed as the field, a list, text, int8 or absent."""
        return "scalar"

    def _payload_wildcard(
        self, dim: Dimension, schema: t.Mapping[str, t.Any], column: str
    ) -> tuple[BaseExpressionAPI, BaseExpressionAPI]:
        raw = ma.col(column)
        wildcard = typed_marker_predicate(raw, schema[column], _markers(dim))
        payload, _ = type_family(dim.data_type).bind_rule(dim.field, raw, schema[column], wildcard)
        return payload, wildcard

    def bind(self, dim: Dimension, schema: t.Mapping[str, t.Any]) -> list[BaseExpressionAPI]:
        """Native payload and wildcard-state bindings of every rule operand; no admission."""
        columns = []
        for endpoint, column in self._endpoints(dim):
            if column is None or column not in schema:
                raise ValueError(f"Missing rule operand {column!r}")
            payload, wildcard = self._payload_wildcard(dim, schema, column)
            value_name, state_name = rule_binding_names(dim, endpoint)
            columns.extend([payload.alias(value_name), wildcard.alias(state_name)])
        return columns

    def operand(self, dim: Dimension) -> list[Endpoint]:
        """The bound operands, in operand order."""
        operands = []
        for endpoint, _ in self._endpoints(dim):
            value_name, state_name = rule_binding_names(dim, endpoint)
            operands.append(Endpoint(ma.col(value_name), ma.col(state_name)))
        return operands

    # engine ternary ----------------------------------------------------------
    def score(self, dim: Dimension, operand: list[Endpoint], context: ContextRef) -> BaseExpressionAPI:
        """The int8 ternary of the bound operands against the bound context (1, -1 or 0)."""
        raise NotImplementedError

    @staticmethod
    def _ternary(endpoint: Endpoint, context: ContextRef, matched: BaseExpressionAPI) -> BaseExpressionAPI:
        return ma.when(endpoint.wildcard | ~context.present).then(0).when(matched).then(1).otherwise(-1)  # type: ignore[operator]  # Mountainash #455

    # meaning -----------------------------------------------------------------
    def region(self, dim: Dimension, cells: t.Sequence[t.Any], role: Role = "engine") -> reg.Region:
        """The concrete values one rule (authored ``cells``) matches, as ``role`` reads them."""
        raise NotImplementedError

    # checks and signature ----------------------------------------------------
    def checks(self, dim: Dimension, schema: t.Mapping[str, t.Any]) -> list[Check]:
        """Row checks over the rule relation (blocking breaches and warnings)."""
        return [*self._row_checks(dim, schema), *self._decimal_scale_checks(dim, schema)]

    def _row_checks(self, dim: Dimension, schema: t.Mapping[str, t.Any]) -> list[Check]:
        return []

    def _decimal_scale_checks(self, dim: Dimension, schema: t.Mapping[str, t.Any]) -> list[Check]:
        """D11: an authored DECIMAL value finer than the declared scale is rejected, never rounded.

        The value and its declared-scale reading are compared as floats: backends refuse to compare
        decimals of unrelated precision and scale (Ibis: ``decimal(4, 3)`` against ``decimal(8, 2)``),
        and a decimal cast target cannot be widened beyond 16 digits to make them comparable.
        """
        if not self.quantises_decimal or dim.field.data_type is not DataType.DECIMAL:
            return []
        field, family = dim.field, type_family(dim.data_type)
        found = []
        for column in self.operand_columns(dim):
            dtype = schema[column]
            if self.is_set:
                if not (isinstance(dtype, ListDtype) and isinstance(dtype.element, DecimalDtype)):
                    continue
                element = ma.element()
                differs = element.cast(float).ne(family.quantise(field, element).cast(float))
                finer = ma.col(column).list.filter(differs).list.len().gt(0)
                found.append(
                    Check(
                        "decimal_scale_exceeded",
                        f"{column!r} has an element with more than {field.scale} decimal places",
                        finer.fill_null(False),
                    )
                )
                continue
            if not isinstance(dtype, DecimalDtype):
                continue
            raw = ma.col(column)
            wildcard = typed_marker_predicate(raw, dtype, _markers(dim))
            finer = ~wildcard & raw.is_not_null() & raw.cast(float).ne(family.quantise(field, raw).cast(float))  # type: ignore[operator]  # Mountainash #455
            found.append(
                Check(
                    "decimal_scale_exceeded",
                    f"{column!r} has values with more than {field.scale} decimal places: {{values}}",
                    finer.fill_null(False),
                    evidence_column=column,
                )
            )
        return found

    def signature(
        self, dim: Dimension, schema: t.Mapping[str, t.Any]
    ) -> list[tuple[BaseExpressionAPI, BaseExpressionAPI, BaseExpressionAPI]]:
        """``(wildcard, missing, payload)`` per operand column: the normalized duplicate signature."""
        signature = []
        family = type_family(dim.data_type)
        for _, column in self._endpoints(dim):
            raw = ma.col(column)
            wildcard = typed_marker_predicate(raw, schema[column], _markers(dim))
            missing = raw.is_null() & ~wildcard  # type: ignore[operator]  # Mountainash #455
            signature.append(
                (
                    wildcard,
                    missing,
                    ma.when(wildcard | missing)
                    .then(family.signature_placeholder(dim.field))
                    .otherwise(family.signature_scalar(raw, dim.field)),
                )
            )
        return signature

    # construction ------------------------------------------------------------
    def _cell(
        self, dim: Dimension, schema: t.Mapping[str, t.Any], column: str, *, quantise: bool = True
    ) -> tuple[BaseExpressionAPI, BaseExpressionAPI]:
        raw = ma.col(column)
        value = type_family(dim.data_type).quantise(dim.field, raw) if quantise else raw
        return value, typed_marker_predicate(raw, schema[column], _markers(dim))

    def column_plan(self, dim: Dimension, schema: t.Mapping[str, t.Any]) -> PlanSpec:
        """The grouping kind and lowered cell of the dimension; raises ``StrategyError``."""
        raise NotImplementedError

    def entry_dimension(self, dim: Dimension) -> Dimension | None:
        """The engine dimension reading the stored column this source dimension owns (``None``: none)."""
        if self.stores_outcome:
            return outcome_dimension(dim.dimension_name, outcome_field(dim.dimension_name))
        if self.plan_kind == "positive":
            if type_family(dim.data_type).is_ordered:
                entry = Dimension(
                    dimension_name=dim.context_field,
                    context_field=dim.context_field,
                    match_strategy=MatchStrategy.RANGE,
                    range_min_field=f"{dim.context_field}__lo",
                    range_max_field=f"{dim.context_field}__hi",
                )
                # stored bounds are cut-derived concrete values, never markers (Rules 11)
                object.__setattr__(entry, "_concrete_rule_operands", True)
                return entry
            return Dimension(
                dimension_name=dim.context_field,
                context_field=dim.context_field,
                rule_field=dim.context_field,
                match_strategy=MatchStrategy.EXACT,
            )
        return None

    # application -------------------------------------------------------------
    def context_outcome(self, dim: Dimension, present_columns: set[str], pattern: str | None) -> BaseExpressionAPI:
        """The ternary a context scores on one int8 outcome column (1 match, -1 no match, 0 unknown)."""
        raise NotImplementedError

    def pattern_test(self, value: BaseExpressionAPI, pattern: t.Any) -> BaseExpressionAPI:
        """The backend test of ``value`` against ``pattern`` (pattern strategies only)."""
        raise NotImplementedError

    def pattern_dimension(self, row: t.Mapping[str, t.Any]) -> Dimension:
        """The context-side dimension of one ``pattern_conditions`` row (pattern strategies only)."""
        raise NotImplementedError


# -- equality ---------------------------------------------------------------------------------


class _Equality(StrategyDefinition):
    quantises_decimal = True

    def admits(self, field: ContextField, role: Role) -> bool:
        return True if role == "engine" else type_family(field.data_type).supports_table_equality


def _negation_entry(dim: Dimension, strategy: MatchStrategy) -> Dimension:
    """Engine dimension reading a negation column: its authored value or the field wildcard."""
    return Dimension(
        dimension_name=dim.dimension_name,
        context_field=dim.context_field,
        rule_field=dim.dimension_name,
        match_strategy=strategy,
    )


class Exact(_Equality):
    """The context equals the rule value."""

    name = MatchStrategy.EXACT
    plan_kind = "positive"

    def score(self, dim, operand, context):
        return self._ternary(operand[0], context, operand[0].value.eq(context.value))

    def region(self, dim, cells, role="engine"):
        (value,) = cells
        return reg.Everything() if _is_marker(dim, value) else reg.ValueSet(_points(dim, [value], role))

    def column_plan(self, dim, schema):
        value, wildcard = self._cell(dim, schema, dim.resolved_rule_field)
        return PlanSpec("positive", False, low.point(value, wildcard=wildcard))


class NotEqual(_Equality):
    """The context differs from the rule value."""

    name = MatchStrategy.NOT_EQUAL
    plan_kind = "negation"

    def score(self, dim, operand, context):
        return self._ternary(operand[0], context, operand[0].value.ne(context.value))

    def region(self, dim, cells, role="engine"):
        (value,) = cells
        if _is_marker(dim, value):
            return reg.Everything()
        return reg.ValueSet(_points(dim, [value], role), excluded=True)

    def column_plan(self, dim, schema):
        value, wildcard = self._cell(dim, schema, dim.resolved_rule_field)
        return PlanSpec("negation", False, low.negation(low.point(value, wildcard=wildcard)))

    def entry_dimension(self, dim):
        return _negation_entry(dim, self.name)


class _SetStrategy(_Equality):
    is_set = True
    empty_warning: t.ClassVar[tuple[str, str]]

    def operand_shape(self, dim):
        return "list"

    def _payload_wildcard(self, dim, schema, column):
        wildcard, _, payload = set_state_schema(schema, dim, column)
        return payload, wildcard

    def signature(self, dim, schema):
        raw = ma.col(dim.resolved_rule_field)
        marker = dim.field.wildcard
        wildcard = (
            raw.is_null()
            if dim.field.wildcard_declared and marker is None
            else raw.list.contains(exact_literal(marker)).fill_null(False)
            if dim.field.wildcard_declared
            else ma.lit(False)
        )
        payload = ma.when(wildcard).then(raw.list.filter(ma.lit(False))).otherwise(raw)
        return [(wildcard, ma.lit(False), type_family(dim.data_type).signature_list(payload, dim.field))]

    def _row_checks(self, dim, schema):
        column = dim.resolved_rule_field
        raw = ma.col(column)
        found = []
        if schema_admits_list(schema[column], dim.field):
            ordered = raw.list.sort()
            null_element = raw.list.len().gt(0) & (ordered.list.first().is_null() | ordered.list.last().is_null())
            found.append(Check("null_list_element", f"{column!r} contains null", null_element.fill_null(False)))
            mixed = _mixed_marker(dim, schema[column], column)
            if mixed is not None:
                found.append(
                    Check("mixed_wildcard_set", f"{column!r} mixes the wildcard marker with values", mixed.fill_null(False))
                )
        kind, detail = self.empty_warning
        found.append(Check(kind, f"{column!r} {detail}", raw.list.len().eq(0).fill_null(False), severity="warning"))
        return found

    def _cell_region(self, dim: Dimension, cell: t.Any, role: Role) -> reg.Region | frozenset:
        """``Everything`` for the wildcard cell, else the authored values the field can hold."""
        if cell is None:  # a whole-list null is the wildcard only when null is the declared marker
            return reg.Everything() if (dim.field.wildcard_declared and dim.field.wildcard is None) else reg.Unknown()
        values = list(cell)
        marker = dim.field.wildcard
        if dim.field.wildcard_declared and marker is not None and len(values) == 1 and values[0] == marker:
            return reg.Everything()
        return _points(dim, values, role)

    def _lowered(self, dim: Dimension, schema: t.Mapping[str, t.Any]):
        wildcard, _, payload = set_state_schema(schema, dim, dim.resolved_rule_field)
        return type_family(dim.data_type).quantise_list(dim.field, payload), wildcard


class SetMembership(_SetStrategy):
    """The context is an element of the rule's list."""

    name = MatchStrategy.SET_MEMBERSHIP
    plan_kind = "positive"
    empty_warning = ("empty_membership_set", "is an empty membership set and can never match")

    def score(self, dim, operand, context):
        return self._ternary(operand[0], context, operand[0].value.list.contains(context.value))

    def region(self, dim, cells, role="engine"):
        values = self._cell_region(dim, cells[0], role)
        return values if isinstance(values, reg.Region) else reg.ValueSet(values)

    def column_plan(self, dim, schema):
        value, wildcard = self._lowered(dim, schema)
        return PlanSpec("positive", False, low.members(value, wildcard=wildcard))


class SetExclusion(_SetStrategy):
    """The context is not an element of the rule's list."""

    name = MatchStrategy.SET_EXCLUSION
    plan_kind = "negation"
    empty_warning = ("empty_exclusion_set", "is an empty exclusion set and excludes nothing")

    def score(self, dim, operand, context):
        return self._ternary(operand[0], context, ~operand[0].value.list.contains(context.value))

    def region(self, dim, cells, role="engine"):
        values = self._cell_region(dim, cells[0], role)
        return values if isinstance(values, reg.Region) else reg.ValueSet(values, excluded=True)

    def column_plan(self, dim, schema):
        value, wildcard = self._lowered(dim, schema)
        return PlanSpec("negation", False, low.negation(low.members(value, wildcard=wildcard)))

    def entry_dimension(self, dim):
        return _negation_entry(dim, self.name)


# -- ordered ----------------------------------------------------------------------------------


class _Ordered(StrategyDefinition):
    plan_kind = "positive"
    quantises_decimal = True

    def admits(self, field, role):
        family = type_family(field.data_type)
        if role == "engine":
            return family.ordered_refusal is None and (family.is_numeric or family.is_temporal)
        return family.is_ordered

    def refusal(self, field):
        family = type_family(field.data_type)
        if family.ordered_refusal is not None:
            return family.ordered_refusal
        if not (family.is_numeric or family.is_temporal):
            return f"{self.name.value} requires a numeric or temporal field"
        return None


class Range(_Ordered):
    """The context lies within the closed interval of two rule endpoints."""

    name = MatchStrategy.RANGE

    def _endpoints(self, dim):
        return [("min", dim.range_min_field), ("max", dim.range_max_field)]

    def score(self, dim, operand, context):
        lower, upper = operand
        lo = self._ternary(lower, context, lower.value.le(context.value))
        hi = self._ternary(upper, context, upper.value.ge(context.value))
        return ma.when(lo.le(hi)).then(lo).otherwise(hi)

    def region(self, dim, cells, role="engine"):
        lo, hi = cells
        return reg.Interval(
            None if _is_marker(dim, lo) else _authored(dim, lo, role),
            None if _is_marker(dim, hi) else _authored(dim, hi, role),
        )

    def column_plan(self, dim, schema):
        (lv, lw), (hv, hw) = (self._cell(dim, schema, column) for column in (dim.range_min_field, dim.range_max_field))
        return PlanSpec("positive", False, low.bounds(lv, hv, low_wildcard=lw, high_wildcard=hw))


class Min(_Ordered):
    """The context is at least the rule value."""

    name = MatchStrategy.MIN

    def score(self, dim, operand, context):
        return self._ternary(operand[0], context, context.value.ge(operand[0].value))

    def region(self, dim, cells, role="engine"):
        (value,) = cells
        return reg.Everything() if _is_marker(dim, value) else reg.Interval(_authored(dim, value, role), None)

    def column_plan(self, dim, schema):
        value, wildcard = self._cell(dim, schema, dim.resolved_rule_field)
        return PlanSpec("positive", False, low.bounds(value, None, low_wildcard=wildcard))


class Max(_Ordered):
    """The context is at most the rule value."""

    name = MatchStrategy.MAX

    def score(self, dim, operand, context):
        return self._ternary(operand[0], context, context.value.le(operand[0].value))

    def region(self, dim, cells, role="engine"):
        (value,) = cells
        return reg.Everything() if _is_marker(dim, value) else reg.Interval(None, _authored(dim, value, role))

    def column_plan(self, dim, schema):
        value, wildcard = self._cell(dim, schema, dim.resolved_rule_field)
        return PlanSpec("positive", False, low.bounds(None, value, high_wildcard=wildcard))


# -- ternary: presence, truthy, outcome ------------------------------------------------------


class _Ternary(StrategyDefinition):
    plan_kind = "ternary"
    stores_outcome = True

    def admits(self, field, role):
        return True


class Presence(_Ternary):
    """``IS_NULL`` requires an absent value, ``IS_NOT_NULL`` a present one."""

    name = MatchStrategy.PRESENCE
    tests_nullness = True

    def operand_shape(self, dim):
        return "text"

    def _payload_wildcard(self, dim, schema, column):
        raw = ma.col(column)
        return raw, typed_marker_predicate(raw, schema[column], _markers(dim))

    def score(self, dim, operand, context):
        op = operand[0]
        # Suppliedness and the original nullness, never the value-marker classification: an
        # explicit null is a known null even when null is the field's declared wildcard.
        return (
            ma.when(op.wildcard | ~context.supplied)
            .then(0)
            .when(context.null)
            .then(ma.when(op.value.eq("IS_NULL")).then(1).otherwise(-1))
            .otherwise(ma.when(op.value.eq("IS_NOT_NULL")).then(1).otherwise(-1))
        )

    def region(self, dim, cells, role="engine"):
        (value,) = cells
        if _is_marker(dim, value):
            return reg.Everything()
        return reg.Null() if value == "IS_NULL" else reg.NotNull()

    def _row_checks(self, dim, schema):
        column = dim.resolved_rule_field
        value = ma.col(column)
        declared = typed_marker_predicate(value, schema[column], _markers(dim))
        invalid = value.ne("IS_NULL") & value.ne("IS_NOT_NULL") & ~declared
        return [Check("invalid_presence_value", f"{column!r} must be IS_NULL or IS_NOT_NULL", invalid.fill_null(False))]

    def signature(self, dim, schema):
        # A PRESENCE rule column holds text whatever the field's data type.
        raw = ma.col(dim.resolved_rule_field)
        wildcard = typed_marker_predicate(raw, schema[dim.resolved_rule_field], _markers(dim))
        missing = raw.is_null() & ~wildcard
        return [(wildcard, missing, ma.when(wildcard | missing).then(ma.lit("")).otherwise(raw))]

    def column_plan(self, dim, schema):
        raw = ma.col(dim.resolved_rule_field)
        wildcard = typed_marker_predicate(raw, schema[dim.resolved_rule_field], _markers(dim))
        return PlanSpec("ternary", True, low.outcome(map_presence(raw), wildcard=wildcard))

    def context_outcome(self, dim, present_columns, pattern):
        companion = presence_column(dim.context_field)
        if companion in present_columns:
            return ma.col(companion)
        return ma.when(ma.col(dim.context_field).is_null()).then(1).otherwise(-1)


class Truthy(_Ternary):
    """The authored value maps, through the field's truthy table, to the outcome the context must have."""

    name = MatchStrategy.TRUTHY
    binds_context = True

    def score(self, dim, operand, context):
        op = operand[0]
        rule_outcome = ma.when(op.wildcard).then(0).otherwise(truthy_outcome(dim, op.value, ref=context))
        return _outcome_ternary(rule_outcome, truthy_outcome(dim, context.value, context=True, ref=context))

    def region(self, dim, cells, role="engine"):
        (value,) = cells
        if _is_marker(dim, value):
            return reg.Everything()
        mapping = dim.field.truthy
        outcome = mapping.get(value, 0)
        if outcome == 0:
            return reg.Everything()  # scores 0 everywhere: no constraint
        preimage = frozenset(key for key, mapped in mapping.items() if mapped == outcome)
        return reg.Condition(("truthy", dim.context_field), frozenset([outcome]), values=preimage)

    def _row_checks(self, dim, schema):
        column = dim.resolved_rule_field
        if not schema_admits_scalar(schema[column], dim.field):
            return []
        value, wildcard = self._cell(dim, schema, column, quantise=False)
        mapped = [key for key in dim.field.truthy if key is not None]
        unmapped = ~wildcard & value.is_not_null()
        if mapped:
            unmapped = unmapped & ~value.is_in(mapped)
        return [Check("unmapped_truthy_value", f"{column!r} is not mapped", unmapped.fill_null(False))]

    def column_plan(self, dim, schema):
        value, wildcard = self._cell(dim, schema, dim.resolved_rule_field, quantise=False)
        return PlanSpec("ternary", True, low.outcome(map_truthy(dim.field, value), wildcard=wildcard))

    def context_outcome(self, dim, present_columns, pattern):
        mapped = truthy_outcome(dim, ma.col(f"__ctx_value_{dim.dimension_name}"), context=True)
        companion = presence_column(dim.context_field)
        if companion in present_columns:
            return ma.when(ma.col(companion).eq(ma.lit(0))).then(0).otherwise(mapped)
        return mapped


class Outcome(_Ternary):
    """The rule carries the ternary outcome the context column must have."""

    name = MatchStrategy.OUTCOME

    def operand_shape(self, dim):
        return "int8"

    def score(self, dim, operand, context):
        op = operand[0]
        # Wildcard state survives an inactive payload becoming null during binding.
        return ma.when(op.wildcard | ~context.present).then(0).otherwise(_outcome_ternary(op.value, context.value))

    def region(self, dim, cells, role="engine"):
        (value,) = cells
        if _is_marker(dim, value) or value == 0:
            return reg.Everything()  # scores 0 everywhere: no constraint
        return reg.Condition(("outcome", dim.context_field), frozenset([value]), outcome_of=lambda observed: observed)

    def _row_checks(self, dim, schema):
        column = dim.resolved_rule_field
        value = ma.col(column)
        invalid = value.ne(-1) & value.ne(0) & value.ne(1)
        return [Check("invalid_outcome_value", f"{column!r} must be -1, 0, or 1", invalid.fill_null(False))]

    def signature(self, dim, schema):
        # An OUTCOME rule column holds -1/0/1 whatever the field's data type.
        raw = ma.col(dim.resolved_rule_field)
        wildcard = typed_marker_predicate(raw, schema[dim.resolved_rule_field], _markers(dim))
        missing = raw.is_null() & ~wildcard
        return [(wildcard, missing, ma.when(wildcard | missing).then(ma.lit(0)).otherwise(raw))]

    def column_plan(self, dim, schema):
        value, wildcard = self._cell(dim, schema, dim.resolved_rule_field, quantise=False)
        return PlanSpec("ternary", True, low.outcome(value, wildcard=wildcard))

    def context_outcome(self, dim, present_columns, pattern):
        return ma.col(dim.context_field).fill_null(0)


# -- patterns ---------------------------------------------------------------------------------


class _Pattern(StrategyDefinition):
    plan_kind = "pattern"
    binds_context = True

    def admits(self, field, role):
        return type_family(field.data_type).supports_pattern

    def refusal(self, field):
        return None if self.admits(field, "engine") else f"{self.name.value} requires STR"

    def region(self, dim, cells, role="engine"):
        (value,) = cells
        return reg.Everything() if _is_marker(dim, value) else reg.Pattern(self.pattern_kind, value)

    def column_plan(self, dim, schema):
        raw = ma.col(dim.resolved_rule_field)
        wildcard = typed_marker_predicate(raw, schema[dim.resolved_rule_field], _markers(dim))
        return PlanSpec("pattern", True, low.matches(raw, self.name, wildcard=wildcard))

    def score(self, dim, operand, context):
        return self._ternary(operand[0], context, self.pattern_test(context.value, operand[0].value))

    def context_outcome(self, dim, present_columns, pattern):
        name = dim.dimension_name
        holds = self.pattern_test(ma.col(f"__ctx_value_{name}"), pattern)
        return ma.when(~ma.col(f"__ctx_present_{name}")).then(0).when(holds).then(1).otherwise(-1)

    def pattern_dimension(self, row):
        return Dimension(
            dimension_name=row["column"],
            context_field=row["context_field"],
            match_strategy=self.name,
            rule_field=row["column"],
        )


class Prefix(_Pattern):
    """The context starts with the rule's text."""

    name = MatchStrategy.PREFIX
    pattern_kind = "prefix"
    py_pattern_test = staticmethod(lambda value, payload: value.startswith(payload))

    def pattern_test(self, value, pattern):
        return value.str.starts_with(pattern)


class Suffix(_Pattern):
    """The context ends with the rule's text."""

    name = MatchStrategy.SUFFIX
    pattern_kind = "suffix"
    py_pattern_test = staticmethod(lambda value, payload: value.endswith(payload))

    def pattern_test(self, value, pattern):
        return value.str.ends_with(pattern)


class Contains(_Pattern):
    """The context contains the rule's text."""

    name = MatchStrategy.CONTAINS
    pattern_kind = "contains"
    py_pattern_test = staticmethod(lambda value, payload: payload in value)

    def pattern_test(self, value, pattern):
        return value.str.contains(pattern)


class Regex(_Pattern):
    """The context matches the rule's regular expression."""

    name = MatchStrategy.REGEX
    pattern_kind = "regex"
    py_pattern_test = staticmethod(_regex_test)

    def _payload_wildcard(self, dim, schema, column):
        payload, wildcard = super()._payload_wildcard(dim, schema, column)
        return ma.when(wildcard).then(ma.lit("")).otherwise(payload), wildcard

    def pattern_test(self, value, pattern):
        return value.str.regex_contains(pattern)


class ContextRegex(_Pattern):
    """A literal regular expression on the dimension; the rules carry no operand column."""

    name = MatchStrategy.CONTEXT_REGEX
    pattern_kind = "regex"
    py_pattern_test = staticmethod(_regex_test)

    def _endpoints(self, dim):
        return []

    def operand_shape(self, dim):
        return "none"

    def score(self, dim, operand, context):
        return (
            ma.when(~context.present)
            .then(0)
            .when(context.value.str.regex_contains(dim.regex_pattern))
            .then(1)
            .otherwise(-1)
        )

    def region(self, dim, cells, role="engine"):
        return reg.Pattern("regex", dim.regex_pattern)

    def signature(self, dim, schema):
        return [(ma.lit(False), ma.lit(False), ma.lit(dim.regex_pattern))]

    def column_plan(self, dim, schema):
        if not dim.regex_pattern:
            raise StrategyError("context_regex requires a dimension regex_pattern")
        return PlanSpec("pattern", True, low.matches(dim.regex_pattern, self.name))

    def pattern_dimension(self, row):
        return Dimension(
            dimension_name=row["column"],
            context_field=row["context_field"],
            match_strategy=self.name,
            regex_pattern=row["pattern"],
        )

    def pattern_test(self, value, pattern):
        return value.str.regex_contains(pattern)


# -- registry ---------------------------------------------------------------------------------

_REGISTRY: dict[MatchStrategy, StrategyDefinition] = {}


def register(definition: StrategyDefinition) -> None:
    """Register ``definition`` (and its Python pattern test) as the one definition of its strategy."""
    _REGISTRY[definition.name] = definition
    if definition.pattern_kind is not None and definition.py_pattern_test is not None:
        reg.register_pattern_test(definition.pattern_kind, definition.py_pattern_test)


for _definition in (
    Exact(),
    NotEqual(),
    SetMembership(),
    SetExclusion(),
    Range(),
    Min(),
    Max(),
    Presence(),
    Truthy(),
    Outcome(),
    Prefix(),
    Suffix(),
    Contains(),
    Regex(),
    ContextRegex(),
):
    register(_definition)


def registered(strategy: MatchStrategy) -> bool:
    """Whether ``strategy`` has a definition."""
    return strategy in _REGISTRY


def strategy_for(strategy: MatchStrategy) -> StrategyDefinition:
    """The one definition of ``strategy``."""
    return _REGISTRY[strategy]


def pattern_dispatch(
    value: BaseExpressionAPI, strategy_column: BaseExpressionAPI, pattern: BaseExpressionAPI
) -> BaseExpressionAPI:
    """Whether ``value`` satisfies ``pattern`` under a per-row strategy name (``pattern_conditions.strategy``).

    One ``when`` per registered pattern kind; the regular-expression kinds (REGEX, CONTEXT_REGEX)
    are the fall-through.
    """
    branches: list[tuple[BaseExpressionAPI, BaseExpressionAPI]] = []
    fallthrough = None
    for definition in _REGISTRY.values():
        if definition.pattern_kind is None:
            continue
        if definition.pattern_kind == "regex":
            fallthrough = definition
            continue
        branches.append((strategy_column.eq(definition.name.value), definition.pattern_test(value, pattern)))
    assert branches and fallthrough is not None
    (first_condition, first_test), *rest = branches
    chain = ma.when(first_condition).then(first_test)
    for condition, test in rest:
        chain = chain.when(condition).then(test)
    return chain.otherwise(fallthrough.pattern_test(value, pattern))
