"""Field families for DecisionTable construction.

Strategy definitions (``mountainash_rules.core.strategies``) lower a rule cell into
a ``core.lowering`` region (``point``, ``bounds``, ``any_value``, ``matches`` or
``outcome``, plus ``members`` and ``negation``); a *field family* interprets that
region:

* ``OrderedField`` (INT, DECIMAL, DATE, DATETIME) cuts the field into closed
  intervals; equality is a one-point interval.
* ``UnorderedField`` (STR, BOOL) uses the values the scope's rules name plus one
  wildcard piece.
* ``TruthyField`` (patterns, TRUTHY, PRESENCE, OUTCOME) holds an int8 required
  ternary outcome per condition.

Region operands are either Python values (semantic tests) or Mountainash
expressions over the rule relation (construction); families never inspect the
values beyond Python-level validity checks, so both use one code path.
"""

from __future__ import annotations

import abc
import typing as t

import mountainash.expressions as ma
from mountainash.expressions import BaseExpressionAPI
from mountainash.relations import Relation, concat

from mountainash_rules.core.constants import MatchStrategy
from mountainash_rules.core.dimension import ContextField, Dimension
from mountainash_rules.core.lowering import (
    AnyValue,
    Bounds,
    Matches,
    Members,
    Negation,
    Outcome,
    Point,
    Region,
    Unsatisfiable,
    any_value,
    bounds,
    matches,
    members,
    outcome,
    point,
    unsatisfiable,
)
from mountainash_rules.core.strategies import pattern_dispatch, strategy_for
from mountainash_rules.core.type_families import type_family
from mountainash_rules.decision_table.errors import DecisionTableError

SCOPE = "scope"
BOUND_SCOPE = "__dt_scope"
BOUND_UUID = "__dt_uuid"
SOURCE_UUID = "source_uuid"
DIMENSION_TAG = "__dim"
REGION_LOW = "__r_lo"
REGION_HIGH = "__r_hi"
CUT = "__cut"
VALUE = "value"
WILDCARD = "wildcard"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def is_expression(value: t.Any) -> bool:
    return isinstance(value, BaseExpressionAPI)


def _flag(value: t.Any) -> BaseExpressionAPI:
    """A wildcard operand (bool or expression) as a boolean expression."""
    return value if is_expression(value) else ma.lit(bool(value))


def _definitely(value: t.Any, truth: bool) -> bool:
    """True when a wildcard operand is the Python bool ``truth``."""
    return isinstance(value, bool) and value is truth


def _static(*values: t.Any) -> bool:
    return not any(is_expression(value) for value in values)


def _union(parts: t.Sequence[Relation]) -> Relation:
    return parts[0] if len(parts) == 1 else concat(list(parts))


def _split_entries(
    entries: t.Sequence[tuple[int, Dimension, Region]], positive: tuple[type, ...]
) -> tuple[list[tuple[int, Region]], list[Region]]:
    """Positive ``(index, region)`` pairs and the regions negated in their own columns."""
    included: list[tuple[int, Region]] = []
    negated: list[Region] = []
    for index, _, region in entries:
        if isinstance(region, Negation):
            negated.append(region.region)
        elif isinstance(region, positive):
            included.append((index, region))
    return included, negated


def _excluded_values(bound: Relation, inner: Region, column: str) -> Relation | None:
    """``(scope, source_uuid, column)`` values a negated region excludes (wildcards exclude none)."""
    scope, uuid = ma.col(BOUND_SCOPE).alias(SCOPE), ma.col(BOUND_UUID).alias(SOURCE_UUID)
    if isinstance(inner, Point):
        value = inner.value if is_expression(inner.value) else ma.lit(inner.value)
        return bound.filter(~_flag(inner.wildcard)).select(scope, uuid, value.alias(column))
    if isinstance(inner, Members):
        return (
            bound.filter(~_flag(inner.wildcard))
            .select(scope, uuid, inner.values.alias(column))
            .explode(column)
            .filter(ma.col(column).is_not_null())
        )
    return None


def required_outcome(region: Region) -> BaseExpressionAPI:
    """Required ternary outcome of an interpreted truthy region (0 when unconstrained)."""
    if isinstance(region, Outcome):
        value = region.value if is_expression(region.value) else ma.lit(region.value)
        return ma.when(_flag(region.wildcard)).then(0).otherwise(value)
    return ma.lit(0)


def concrete_flag(region: Region) -> BaseExpressionAPI:
    """True where an interpreted region constrains the field (is not the field's wildcard)."""
    if isinstance(region, Negation):
        return concrete_flag(region.region)
    if isinstance(region, Bounds):
        low = ma.lit(False) if region.low is None else ~_flag(region.low_wildcard)
        high = ma.lit(False) if region.high is None else ~_flag(region.high_wildcard)
        return low | high
    if isinstance(region, (Point, Members, Matches, Outcome)):
        return ~_flag(region.wildcard)
    return ma.lit(False)


class Field(abc.ABC):
    """Shared behaviour of the three field families."""

    def __init__(self, context_field: ContextField):
        self.context_field = context_field

    @property
    def name(self) -> str:
        return self.context_field.name

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.context_field.name!r})"

    # -- vocabulary ------------------------------------------------------

    def point(self, value: t.Any, *, wildcard: t.Any = False) -> Point:
        return point(value, wildcard=wildcard)

    def bounds(self, low: t.Any = None, high: t.Any = None, **kwargs: t.Any) -> Bounds:
        return bounds(low, high, **kwargs)

    def members(self, values: t.Any, *, wildcard: t.Any = False) -> Members:
        return members(values, wildcard=wildcard)

    def any_value(self) -> AnyValue:
        return any_value()

    def matches(
        self,
        pattern: t.Any,
        strategy: MatchStrategy | None = None,
        *,
        wildcard: t.Any = False,
    ) -> Matches:
        return matches(pattern, strategy, wildcard=wildcard)

    def outcome(self, value: t.Any, *, wildcard: t.Any = False) -> Outcome:
        return outcome(value, wildcard=wildcard)

    def unsatisfiable(self, reason: str) -> Unsatisfiable:
        return unsatisfiable(reason)

    def not_applicable(self, region: Region) -> DecisionTableError:
        return DecisionTableError(
            f"{type(region).__name__} is not applicable to {type(self).__name__}"
        )

    @abc.abstractmethod
    def interpret(self, region: Region) -> Region:
        """Interpret ``region`` for this family (resolving wildcards and bounds)."""

    @abc.abstractmethod
    def unsatisfiable_rules(
        self, bound: Relation, entries: t.Sequence[tuple[int, Dimension, Region]]
    ) -> Relation:
        """``(scope, source_uuid)`` of bound rules whose conditions on this field cannot all hold.

        ``entries`` are ``(dimension index, dimension, interpreted region)`` of one field; the
        coverage uses the same regions, cuts and pieces as construction.
        """

    def _rule_keys(self, rules: Relation) -> Relation:
        return rules.select(ma.col(BOUND_SCOPE).alias(SCOPE), ma.col(BOUND_UUID).alias(SOURCE_UUID))

    def _no_rules(self, bound: Relation) -> Relation:
        return self._rule_keys(bound.filter(ma.lit(False)))

    def _rules(self, rules: Relation) -> Relation:
        return self._rule_keys(rules).unique()

    def _empty_rules(self, bound: Relation, coverage: Relation) -> Relation:
        """Rules of ``bound`` absent from ``coverage`` ``(scope, source_uuid, ...)``."""
        return self._rule_keys(bound).unique().join(
            coverage.select(SCOPE, SOURCE_UUID).unique(), on=[SCOPE, SOURCE_UUID], how="anti"
        )

    # -- rule cells ------------------------------------------------------

    def literal(self, value: t.Any) -> BaseExpressionAPI:
        return value if is_expression(value) else ma.lit(value)

    # -- discrete value plans (shared by every family) -------------------

    def value_regions(
        self, bound: Relation, region: Region, dimension_index: int
    ) -> Relation:
        """``(scope, source_uuid, __dim, value, wildcard)`` rows for one dimension."""
        tag = ma.lit(dimension_index).alias(DIMENSION_TAG)
        scope = ma.col(BOUND_SCOPE).alias(SCOPE)
        uuid = ma.col(BOUND_UUID).alias(SOURCE_UUID)
        if isinstance(region, Negation):
            inner = region.region
            if isinstance(inner, Members):
                return bound.select(
                    scope, uuid, tag, inner.values.alias(VALUE), _flag(inner.wildcard).alias(WILDCARD)
                )
            if isinstance(inner, Point):
                return bound.select(
                    scope, uuid, tag, self.literal(inner.value).alias(VALUE), _flag(inner.wildcard).alias(WILDCARD)
                )
            raise self.not_applicable(region)
        if isinstance(region, Point):
            return bound.select(
                scope, uuid, tag, self.literal(region.value).alias(VALUE), _flag(region.wildcard).alias(WILDCARD)
            )
        if isinstance(region, AnyValue):
            typed_null = ma.lit(None).cast(self.context_field.value_dtype)
            return bound.select(scope, uuid, tag, typed_null.alias(VALUE), ma.lit(True).alias(WILDCARD))
        if isinstance(region, Members):
            wildcard = _flag(region.wildcard)
            wild = bound.filter(wildcard).select(
                scope, uuid, tag, region.values.list.first().alias(VALUE), ma.lit(True).alias(WILDCARD)
            )
            named = (
                bound.filter(~wildcard)
                .select(scope, uuid, tag, region.values.alias(VALUE))
                .explode(VALUE)
                .filter(ma.col(VALUE).is_not_null())
                .with_columns(ma.lit(False).alias(WILDCARD))
            )
            return concat([wild, named])
        if isinstance(region, Outcome):
            value = ma.when(_flag(region.wildcard)).then(0).otherwise(self.literal(region.value)).cast("int8")
            return bound.select(scope, uuid, tag, value.alias(VALUE)).with_columns(
                ma.col(VALUE).eq(0).alias(WILDCARD)
            )
        raise self.not_applicable(region)

    def value_pieces(self, regions: Relation) -> Relation:
        """Each scope's named values plus its wildcard piece: ``(scope, value, wildcard)``."""
        return regions.select(SCOPE, VALUE, WILDCARD).unique()

    def value_coverage(self, regions: Relation, pieces: Relation, dimensions: int) -> Relation:
        """``(scope, source_uuid, value, wildcard)`` covered by every conjoined dimension."""
        named = regions.filter(~ma.col(WILDCARD)).select(SCOPE, SOURCE_UUID, DIMENSION_TAG, VALUE)
        by_value = named.join(pieces.filter(~ma.col(WILDCARD)), on=[SCOPE, VALUE], how="inner")
        wildcard_rows = regions.filter(ma.col(WILDCARD)).select(SCOPE, SOURCE_UUID, DIMENSION_TAG)
        by_wildcard = wildcard_rows.join(pieces, on=SCOPE, how="inner")
        columns = [SCOPE, SOURCE_UUID, DIMENSION_TAG, VALUE, WILDCARD]
        covered = concat([by_value.select(*columns), by_wildcard.select(*columns)], distinct=True)
        return _conjoin(covered, [SCOPE, SOURCE_UUID, VALUE, WILDCARD], dimensions)


def _conjoin(covered: Relation, keys: list[str], dimensions: int) -> Relation:
    """Keep pieces covered by all ``dimensions`` conjoined dimensions of one column."""
    if dimensions == 1:
        return covered.select(*keys).unique()
    return (
        covered.group_by(*keys)
        .agg(ma.count_records().alias("__n"))
        .filter(ma.col("__n").eq(dimensions))
        .select(*keys)
    )


# ---------------------------------------------------------------------------
# OrderedField
# ---------------------------------------------------------------------------


class OrderedField(Field):
    """INT, DECIMAL, DATE and DATETIME: closed intervals cut at concrete type bounds."""

    def __init__(self, context_field: ContextField):
        if not type_family(context_field.data_type).is_ordered:
            raise DecisionTableError(
                f"OrderedField requires INT, DECIMAL, DATE or DATETIME, not {context_field.data_type.value}"
            )
        super().__init__(context_field)

    # -- concrete type bounds and steps (Python values) ------------------

    @property
    def minimum(self) -> t.Any:
        return type_family(self.context_field.data_type).bounds(self.context_field)[0]

    @property
    def maximum(self) -> t.Any:
        return type_family(self.context_field.data_type).bounds(self.context_field)[1]

    def successor(self, value: t.Any) -> t.Any:
        """Next representable value, or ``None`` at the maximum (nothing beyond it is computed)."""
        if value >= self.maximum:
            return None
        return self.context_field.successor(value)

    def predecessor(self, value: t.Any) -> t.Any:
        """Previous representable value, or ``None`` at the minimum."""
        if value <= self.minimum:
            return None
        return value - type_family(self.context_field.data_type).step(self.context_field)

    def reduce(self, value: t.Any) -> t.Any:
        """Reduce a Python context value to the declared resolution."""
        return type_family(self.context_field.data_type).reduce(self.context_field, value)

    # -- expressions -----------------------------------------------------

    def literal(self, value: t.Any) -> BaseExpressionAPI:
        return type_family(self.context_field.data_type).literal(self.context_field, value)

    def quantise(self, value: BaseExpressionAPI) -> BaseExpressionAPI:
        """Canonical authored value: DECIMAL at declared scale, DATETIME at its unit."""
        return type_family(self.context_field.data_type).quantise(self.context_field, value)

    def shift(self, value: BaseExpressionAPI, direction: int) -> BaseExpressionAPI:
        """Successor (``+1``) or predecessor (``-1``) of an expression, one declared step."""
        return type_family(self.context_field.data_type).shift(self.context_field, value, direction)

    # -- interpretation --------------------------------------------------

    def interpret(self, region: Region) -> Region:
        if isinstance(region, Unsatisfiable):
            return region
        if isinstance(region, Point):
            return self.interpret(
                Bounds(region.value, region.value, region.wildcard, region.wildcard)
            )
        if isinstance(region, AnyValue):
            return Bounds()
        if isinstance(region, Bounds):
            if (
                _static(region.low, region.high)
                and region.low is not None
                and region.high is not None
                and not _definitely(region.low_wildcard, True)
                and not _definitely(region.high_wildcard, True)
                and region.low > region.high
            ):
                return self.unsatisfiable(f"empty interval [{region.low!r}, {region.high!r}]")
            return region
        if isinstance(region, Members):
            if _static(region.values) and not region.values and not _definitely(region.wildcard, True):
                return self.unsatisfiable("empty set")
            return region
        if isinstance(region, Negation) and isinstance(region.region, (Point, Members, AnyValue)):
            return region
        raise self.not_applicable(region)

    def unsatisfiable_rules(
        self, bound: Relation, entries: t.Sequence[tuple[int, Dimension, Region]]
    ) -> Relation:
        """Rules whose interval coverage is empty once negated values are removed."""
        positive, negated = _split_entries(entries, (Bounds, Members))
        if not positive:
            return self._no_rules(bound)
        regions = _union([self.interval_regions(bound, region, index) for index, region in positive])
        excluded = [
            relation
            for inner in negated
            if (relation := _excluded_values(bound, inner, REGION_LOW)) is not None
        ]
        columns = ("__u_lo", "__u_hi")
        bounds = regions.select(SCOPE, SOURCE_UUID, REGION_LOW, REGION_HIGH)
        points = [
            relation.with_columns(ma.col(REGION_LOW).alias(REGION_HIGH)).select(
                SCOPE, SOURCE_UUID, REGION_LOW, REGION_HIGH
            )
            for relation in excluded
        ]
        pieces = self.pieces(self.cuts(_union([bounds, *points])), columns)
        coverage = self.interval_coverage(regions, pieces, columns, len(positive))
        for relation in excluded:
            coverage = coverage.join(
                relation.select(
                    SCOPE, SOURCE_UUID, ma.col(REGION_LOW).alias(columns[0]), ma.col(REGION_LOW).alias(columns[1])
                ),
                on=[SCOPE, SOURCE_UUID, *columns],
                how="anti",
            )
        return self._empty_rules(bound, coverage)

    # -- relational pieces ----------------------------------------------

    def _bound(self, value: t.Any, wildcard: t.Any, default: t.Any) -> BaseExpressionAPI:
        if value is None or _definitely(wildcard, True):
            return self.literal(default)
        if _definitely(wildcard, False):
            return self.literal(value)
        return ma.when(wildcard).then(self.literal(default)).otherwise(self.literal(value))

    def interval_regions(
        self, bound: Relation, region: Region, dimension_index: int
    ) -> Relation:
        """``(scope, source_uuid, __dim, __r_lo, __r_hi)`` closed intervals for one dimension."""
        tag = ma.lit(dimension_index).alias(DIMENSION_TAG)
        scope = ma.col(BOUND_SCOPE).alias(SCOPE)
        uuid = ma.col(BOUND_UUID).alias(SOURCE_UUID)
        if isinstance(region, Bounds):
            low = self._bound(region.low, region.low_wildcard, self.minimum)
            high = self._bound(region.high, region.high_wildcard, self.maximum)
            return bound.select(
                scope, uuid, tag, low.alias(REGION_LOW), high.alias(REGION_HIGH)
            ).filter(ma.col(REGION_LOW).le(ma.col(REGION_HIGH)))
        if isinstance(region, Members):
            wildcard = _flag(region.wildcard)
            wild = bound.filter(wildcard).select(
                scope,
                uuid,
                tag,
                self.literal(self.minimum).alias(REGION_LOW),
                self.literal(self.maximum).alias(REGION_HIGH),
            )
            named = (
                bound.filter(~wildcard)
                .select(scope, uuid, tag, region.values.alias(REGION_LOW))
                .explode(REGION_LOW)
                .filter(ma.col(REGION_LOW).is_not_null())
                .with_columns(ma.col(REGION_LOW).alias(REGION_HIGH))
            )
            return concat([wild, named])
        raise self.not_applicable(region)

    def regions(self, bound: Relation, region: Region, dimension_index: int) -> Relation:
        """Standard region relation of one interpreted dimension region."""
        if isinstance(region, (Bounds, Members)):
            return self.interval_regions(bound, region, dimension_index)
        return self.value_regions(bound, region, dimension_index)

    def cuts(self, regions: Relation) -> Relation:
        """Each scope's ordered cut values: interval starts, successors of ends, and the minimum."""
        starts = regions.select(SCOPE, ma.col(REGION_LOW).alias(CUT))
        stops = regions.filter(ma.col(REGION_HIGH).lt(self.literal(self.maximum))).select(
            SCOPE, self.shift(ma.col(REGION_HIGH), 1).alias(CUT)
        )
        floor = regions.select(SCOPE).unique().with_columns(self.literal(self.minimum).alias(CUT))
        return concat([starts, stops, floor], distinct=True)

    def pieces(self, cuts: Relation, columns: tuple[str, str]) -> Relation:
        """Closed pieces ``(scope, lo, hi)``; the last piece ends at the concrete maximum."""
        low, high = columns
        following = ma.col(CUT).lead(1).over(SCOPE, order_by=CUT).alias("__next")
        ended = ma.col("__next").is_null()
        return cuts.with_columns(following).select(
            ma.col(SCOPE),
            ma.col(CUT).alias(low),
            ma.when(ended)
            .then(self.literal(self.maximum))
            .otherwise(self.shift(ma.col("__next"), -1))
            .alias(high),
        )

    def interval_coverage(
        self, regions: Relation, pieces: Relation, columns: tuple[str, str], dimensions: int
    ) -> Relation:
        """``(scope, source_uuid, lo, hi)`` pieces inside every conjoined dimension's intervals."""
        low, high = columns
        joined = regions.join(pieces, on=SCOPE, how="inner").filter(
            ma.col(REGION_LOW).le(ma.col(low)) & ma.col(high).le(ma.col(REGION_HIGH))
        )
        covered = joined.select(SCOPE, SOURCE_UUID, DIMENSION_TAG, low, high).unique()
        return _conjoin(covered, [SCOPE, SOURCE_UUID, low, high], dimensions)

    # -- derivation of the engine-readable table columns -----------------

    def entry_columns(self, name: str) -> tuple[str, str]:
        return f"{name}__lo", f"{name}__hi"


# ---------------------------------------------------------------------------
# UnorderedField
# ---------------------------------------------------------------------------


class UnorderedField(Field):
    """STR and BOOL: the values a scope's rules name plus one wildcard piece."""

    def __init__(self, context_field: ContextField):
        if not type_family(context_field.data_type).is_unordered:
            raise DecisionTableError(
                f"UnorderedField requires STR or BOOL, not {context_field.data_type.value}"
            )
        super().__init__(context_field)

    def interpret(self, region: Region) -> Region:
        if isinstance(region, Unsatisfiable):
            return region
        if isinstance(region, Point):
            return AnyValue() if _definitely(region.wildcard, True) else region
        if isinstance(region, Members):
            if _definitely(region.wildcard, True):
                return AnyValue()
            if _static(region.values) and not region.values:
                return self.unsatisfiable("empty set")
            return region
        if isinstance(region, AnyValue):
            return region
        if isinstance(region, Negation) and isinstance(region.region, (Point, Members, AnyValue)):
            return region
        raise self.not_applicable(region)

    def unsatisfiable_rules(
        self, bound: Relation, entries: t.Sequence[tuple[int, Dimension, Region]]
    ) -> Relation:
        """Rules whose positive regions share no named value once negated values are removed."""
        positive, negated = _split_entries(entries, (Point, Members, AnyValue))
        if not positive:
            return self._no_rules(bound)
        regions = _union([self.value_regions(bound, region, index) for index, region in positive])
        coverage = self.value_coverage(regions, self.value_pieces(regions), len(positive))
        for inner in negated:
            excluded = _excluded_values(bound, inner, VALUE)
            if excluded is not None:
                coverage = coverage.join(excluded, on=[SCOPE, SOURCE_UUID, VALUE], how="anti")
        return self._empty_rules(bound, coverage)

    def regions(self, bound: Relation, region: Region, dimension_index: int) -> Relation:
        return self.value_regions(bound, region, dimension_index)

    def entry_columns(self, name: str) -> tuple[str]:
        return (name,)


# ---------------------------------------------------------------------------
# TruthyField
# ---------------------------------------------------------------------------


class TruthyField(Field):
    """Ternary conditions: patterns, TRUTHY, PRESENCE and OUTCOME dimensions.

    The stored form is an int8 required outcome per condition (1 match/required,
    -1 required opposite, 0 no requirement); it is read as OUTCOME by the engine.
    """

    def interpret(self, region: Region) -> Region:
        if isinstance(region, Unsatisfiable):
            return region
        if isinstance(region, Matches):
            return Outcome(1, region.wildcard, region)
        if isinstance(region, Outcome):
            if _static(region.value) and region.value not in (-1, 0, 1):
                raise DecisionTableError(f"outcome must be -1, 0 or 1, not {region.value!r}")
            return region
        if isinstance(region, AnyValue):
            return Outcome(0)
        raise self.not_applicable(region)

    def unsatisfiable_rules(
        self, bound: Relation, entries: t.Sequence[tuple[int, Dimension, Region]]
    ) -> Relation:
        """Rules whose conflicting required outcomes (same strategy, one field) cannot both hold."""
        by_strategy: dict[t.Any, list[BaseExpressionAPI]] = {}
        for _, dimension, region in entries:
            if strategy_for(dimension.match_strategy).stores_outcome:
                by_strategy.setdefault(dimension.match_strategy, []).append(required_outcome(region))
        conflict = ma.lit(False)
        for outcomes in by_strategy.values():
            for i, left in enumerate(outcomes):
                for right in outcomes[i + 1 :]:
                    conflict = conflict | (left.eq(1) & right.eq(-1)) | (left.eq(-1) & right.eq(1))
        if not by_strategy:
            return self._no_rules(bound)
        return self._rules(bound.filter(conflict.fill_null(False)))

    @classmethod
    def classify(cls, strategy: BaseExpressionAPI, value: BaseExpressionAPI, pattern: t.Any) -> BaseExpressionAPI:
        """Ternary outcome of a concrete value: 1 on a match, -1 otherwise, 0 when missing.

        ``strategy`` is an expression of strategy names (``pattern_conditions.strategy``).
        """
        return (
            ma.when(value.is_null())
            .then(0)
            .when(pattern_dispatch(value, strategy, pattern))
            .then(1)
            .otherwise(-1)
        )

    def regions(self, bound: Relation, region: Region, dimension_index: int) -> Relation:
        return self.value_regions(bound, region, dimension_index)

    def entry_columns(self, name: str) -> tuple[str]:
        return (name,)


# ---------------------------------------------------------------------------
# Family selection
# ---------------------------------------------------------------------------


def family_for(dimension: Dimension) -> Field:
    """The field family a dimension's plan kind is interpreted by."""
    if strategy_for(dimension.match_strategy).plan_kind in ("ternary", "pattern"):
        return TruthyField(dimension.field)
    if type_family(dimension.field.data_type).is_ordered:
        return OrderedField(dimension.field)
    return UnorderedField(dimension.field)
