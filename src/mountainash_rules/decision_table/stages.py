"""Relational construction stages of a DecisionTable.

Stages (each is a function over Mountainash relations, backend independent):

a. ``stage_a_boundaries`` binds the validated rules into one *column plan* per
   table column group and produces, per plan, the rules' regions, the ordered
   cut values or each scope's named values, and the derived pattern conditions.
b. ``stage_b_pieces`` turns cut values into closed pieces and named values into
   pieces per field and scope.
c. ``stage_c_coverage`` computes each rule's coverage per column, and the
   covered ``(scope, source_uuid, cell columns)`` rows that stages d-f
   (contributor words, folds, emitted entries) consume.
d. ``stage_d_membership`` turns the covered rows into each cell's contributor
   words (dynamic 63-bit int64 words, see ``masks``) and assigns
   ``entry_sources_id`` by sorted natural word tuple within each scope.
e. ``stage_e_entry_sources`` decodes the words into
   ``entry_sources(scope, entry_sources_id, source_uuid)`` and folds each
   declared output once per contributing rule per contributor set.
f. ``stage_f_entries`` emits ``entries`` (one row per covered cell with ``entry_id``, its
   ``entry_sources_id`` and folded outputs) beside ``entry_sources`` and
   ``pattern_conditions``.

Natural keys are scope, plan, sorted cut/value and rule UUID, never row order.  ``entry_id`` numbers the entries by sorted ``(scope, cell
columns)``.

Column plans (one table column group each):

* positive column of a field: ``<field>__lo``/``<field>__hi`` for ordered fields,
  ``<field>`` for unordered fields; EXACT/SET_MEMBERSHIP/RANGE/MIN/MAX dimensions
  sharing the field are conjoined;
* negation column per NOT_EQUAL/SET_EXCLUSION dimension: its authored value (or
  list) or the field wildcard;
* int8 required-outcome column per TRUTHY, PRESENCE or OUTCOME dimension, per
  CONTEXT_REGEX dimension, and per distinct pattern of a REGEX/PREFIX/SUFFIX/
  CONTAINS dimension (``<dimension>__pattern_<k>``, ``k`` the pattern's sorted
  ordinal).
"""

from __future__ import annotations

import typing as t
from dataclasses import dataclass

import mountainash.expressions as ma
from mountainash.relations import Relation, concat

from mountainash_rules.core.dimension import Dimension
from mountainash_rules.decision_table.errors import DecisionTableError
from mountainash_rules.decision_table.fields import (
    BOUND_SCOPE,
    BOUND_UUID,
    SCOPE,
    SOURCE_UUID,
    VALUE,
    WILDCARD,
    Field,
    OrderedField,
    TruthyField,
    family_for,
    is_expression,
)
from mountainash_rules.core.lowering import Outcome, Region, Unsatisfiable
from mountainash_rules.core.errors import StrategyError
from mountainash_rules.core.strategies import PlanSpec, outcome_dimension, strategy_for
from mountainash_rules.decision_table.folds import fold_contributions
from mountainash_rules.decision_table.helpers import check_sources
from mountainash_rules.decision_table.masks import (
    ENTRY_SOURCES_ID,
    bit_lookup,
    cell_entry_sources_ids,
    decode_entry_sources,
    membership_words,
    rule_ordinals,
    word_column,
    word_count,
    word_tuple_ids,
)
from mountainash_rules.decision_table.prevalidate import ValidatedRules

ENTRY_ID = "entry_id"
RESERVED_COLUMNS = frozenset({SCOPE, SOURCE_UUID, ENTRY_ID, ENTRY_SOURCES_ID})
PATTERN_CONDITION_COLUMNS = ("column", "context_field", "strategy", "pattern")


class Materializer:
    """How stages reach the backend: scalar reads and reuse boundaries.

    The default does the work in place: ``checkpoint`` returns the relation unchanged and
    ``count_rows`` executes it.  The build orchestrator supplies a materialization scope's
    checkpoints and counts the backend executions it issues.
    """

    def checkpoint(self, relation: Relation, *, replaces: Relation | None = None) -> Relation:
        """A reusable boundary: ``relation`` itself, or a snapshot that replaces ``replaces``."""
        return relation

    def count_rows(self, relation: Relation) -> int:
        """A scalar read (one backend execution)."""
        return relation.count_rows()


DIRECT = Materializer()


@dataclass(frozen=True)
class ColumnPlan:
    """One table column group derived from one or more source dimensions."""

    name: str
    kind: t.Literal["interval", "value"]
    role: t.Literal["positive", "negation", "outcome"]
    family: Field
    dimensions: tuple[Dimension, ...]
    columns: tuple[str, ...]

    def entry_dimension(self) -> Dimension:
        """The engine dimension that reads this plan's table columns."""
        if self.role == "outcome":
            return outcome_dimension(self.name, self.family.name)
        entry = strategy_for(self.dimensions[0].match_strategy).entry_dimension(self.dimensions[0])
        assert entry is not None, "a column plan's strategy stores an entry dimension"
        return entry

    def interval_columns(self) -> tuple[str, str]:
        """The low and high columns of an interval plan."""
        low, high = self.columns
        return low, high

    def ordered_family(self) -> OrderedField:
        """The ordered family of an interval plan."""
        if not isinstance(self.family, OrderedField):
            raise DecisionTableError(f"Plan {self.name!r} is not an ordered field plan")
        return self.family


@dataclass(frozen=True)
class Boundaries:
    """Stage a: regions per plan, ordered cuts, named values, pattern conditions."""

    plans: tuple[ColumnPlan, ...]
    sources: Relation
    regions: dict[str, Relation]
    cuts: dict[str, Relation]
    named_values: dict[str, Relation]
    pattern_conditions: Relation


@dataclass(frozen=True)
class Pieces:
    """Stage b: ordered pieces ``(scope, lo, hi)`` and value pieces ``(scope, value, wildcard)``."""

    by_plan: dict[str, Relation]


@dataclass(frozen=True)
class Coverage:
    """Stage c: per-plan coverage and the covered cell rows of every rule."""

    by_plan: dict[str, Relation]
    cell_coverage: Relation
    cell_columns: tuple[str, ...]
    sources: Relation | None = None


@dataclass(frozen=True)
class Membership:
    """Stage d: contributor words per covered cell and the ids of their word tuples.

    ``cell_words`` is ``(scope, cell columns..., word columns...)`` with one row per covered
    cell; ``word_ids`` is ``(scope, entry_sources_id, word columns...)`` with one row per
    distinct word tuple in a scope; ``cells`` is ``(scope, cell columns..., entry_sources_id)``;
    ``ordinals`` is ``(scope, source_uuid, __word_index, __word_bit)`` for the contributors;
    ``lookup`` is the 63-row bit lookup, built on the rules' own backend, that stage e decodes with.
    """

    ordinals: Relation
    words: int
    word_columns: tuple[str, ...]
    cell_columns: tuple[str, ...]
    cell_words: Relation
    word_ids: Relation
    cells: Relation
    lookup: Relation | None = None


@dataclass(frozen=True)
class EntrySourcesAndFolds:
    """Stage e: ``entry_sources`` and one folded output row per scope and contributor set.

    ``outputs`` is ``(scope, entry_sources_id, output names...)``: a scope without an output
    declares null in that output's column.
    """

    entry_sources: Relation
    outputs: Relation
    output_names: tuple[str, ...]


@dataclass(frozen=True)
class Emitted:
    """Stage f: the table's relations.

    ``entries`` is ``(entry_id, scope, cell columns..., entry_sources_id, output names...)``;
    ``entry_sources`` is ``(scope, entry_sources_id, source_uuid)``; ``pattern_conditions`` is
    ``(column, context_field, strategy, pattern)``.
    """

    entries: Relation
    entry_sources: Relation
    pattern_conditions: Relation


# ---------------------------------------------------------------------------
# Stage a
# ---------------------------------------------------------------------------


def _bound_rules(validated: ValidatedRules) -> Relation:
    metadata = validated.source_metadata
    rules = check_sources(validated.rules, metadata)
    scope = ma.lit("default") if metadata.scope_column is None else ma.col(metadata.scope_column)
    uuid_column = metadata.uuid_column
    assert uuid_column is not None, "check_sources requires the declared identity column"
    return rules.with_columns(scope.alias(BOUND_SCOPE), ma.col(uuid_column).alias(BOUND_UUID))


def _plan_spec(dimension: Dimension, schema: t.Mapping[str, t.Any]) -> PlanSpec:
    """The dimension's column plan; a definition's ``StrategyError`` is the table's ``DecisionTableError``."""
    try:
        return strategy_for(dimension.match_strategy).column_plan(dimension, schema)
    except StrategyError as exc:
        raise DecisionTableError(str(exc)) from exc


def _dimension_region(spec: PlanSpec, dimension: Dimension) -> tuple[Field, Region]:
    family = family_for(dimension)
    region = family.interpret(spec.lowered)
    if isinstance(region, Unsatisfiable):
        raise DecisionTableError(f"{dimension.dimension_name!r}: {region.reason}")
    return family, region


def _pattern_ordinals(bound: Relation, pattern: str, wildcard: t.Any, ordinal: str) -> Relation:
    """Distinct non-wildcard patterns with their sorted 0-based ordinal."""
    patterns = bound.filter(~wildcard).select(ma.col(pattern)).unique()
    return patterns.with_columns(
        (ma.col(pattern).row_number().over(order_by=pattern) - 1).cast(int).alias(ordinal)
    )


def _empty_conditions(bound: Relation) -> Relation:
    return bound.filter(ma.lit(False)).select(
        *(ma.lit("").alias(name) for name in PATTERN_CONDITION_COLUMNS)
    )


def _validate_columns(plans: t.Sequence[ColumnPlan]) -> None:
    seen: set[str] = set(RESERVED_COLUMNS)
    for plan in plans:
        for column in plan.columns:
            if column in seen:
                raise DecisionTableError(f"Table column {column!r} is declared twice or reserved")
            seen.add(column)


def stage_a_boundaries(validated: ValidatedRules, reuse: Materializer = DIRECT) -> Boundaries:
    """Stage a: ordered cut values and each scope's named values, per column plan.

    Each plan's regions are read by its cuts and again by its coverage, so they are reuse
    boundaries.
    """
    metadata = validated.source_metadata
    bound = _bound_rules(validated)

    # Group positive dimensions by field, preserving first appearance in the metadata.
    schema = bound.collect_schema(allow_execution=False)
    specs = {index: _plan_spec(dimension, schema) for index, dimension in enumerate(metadata.dimensions)}
    layout: list[tuple[str, t.Any]] = []
    positive: dict[str, list[tuple[int, Dimension]]] = {}
    for index, dimension in enumerate(metadata.dimensions):
        if specs[index].kind == "positive":
            if dimension.context_field not in positive:
                positive[dimension.context_field] = []
                layout.append(("positive", dimension.context_field))
            positive[dimension.context_field].append((index, dimension))
        else:
            layout.append(("dimension", (index, dimension)))

    plans: list[ColumnPlan] = []
    regions: dict[str, Relation] = {}
    conditions: list[Relation] = []

    def add(plan: ColumnPlan, relations: t.Sequence[Relation]) -> None:
        plans.append(plan)
        regions[plan.name] = reuse.checkpoint(
            relations[0] if len(relations) == 1 else concat(list(relations))
        )

    for kind, payload in layout:
        if kind == "positive":
            dims = positive[payload]
            parts = []
            family: Field | None = None
            for index, dimension in dims:
                family, region = _dimension_region(specs[index], dimension)
                parts.append(family.regions(bound, region, index))
            assert family is not None, "a positive group has at least one dimension"
            ordered = isinstance(family, OrderedField)
            columns = family.entry_columns(payload)
            add(
                ColumnPlan(payload, "interval" if ordered else "value", "positive", family,
                           tuple(d for _, d in dims), tuple(columns)),
                parts,
            )
            continue

        index, dimension = payload
        family, region = _dimension_region(specs[index], dimension)
        if specs[index].kind == "negation":
            add(
                ColumnPlan(dimension.dimension_name, "value", "negation", family, (dimension,),
                           (dimension.dimension_name,)),
                [family.regions(bound, region, index)],
            )
        elif specs[index].kind == "pattern":
            condition = region.condition if isinstance(region, Outcome) else None
            assert condition is not None, "a pattern dimension interprets to an outcome carrying its condition"
            if not is_expression(condition.pattern):
                name = dimension.dimension_name
                add(
                    ColumnPlan(name, "value", "outcome", family, (dimension,), (name,)),
                    [family.regions(bound, Outcome(1), index)],
                )
                conditions.append(
                    bound.limit(1).select(
                        ma.lit(name).alias("column"),
                        ma.lit(dimension.context_field).alias("context_field"),
                        ma.lit(dimension.match_strategy.value).alias("strategy"),
                        ma.lit(condition.pattern).alias("pattern"),
                    )
                )
                continue
            pattern, ordinal = f"__pat_{index}", f"__ord_{index}"
            bound = bound.with_columns(condition.pattern.alias(pattern))
            ordinals = _pattern_ordinals(bound, pattern, condition.wildcard, ordinal)
            count = reuse.count_rows(ordinals)
            bound = bound.join(ordinals, on=pattern, how="left")
            prefix = f"{dimension.dimension_name}__pattern_"
            for k in range(count):
                required = ma.when(ma.col(ordinal).eq(k)).then(1).otherwise(0)
                name = f"{prefix}{k}"
                add(
                    ColumnPlan(name, "value", "outcome", family, (dimension,), (name,)),
                    [family.regions(bound, Outcome(required), index)],
                )
            conditions.append(
                ordinals.select(
                    (ma.lit(prefix) + ma.col(ordinal).cast(str)).alias("column"),
                    ma.lit(dimension.context_field).alias("context_field"),
                    ma.lit(dimension.match_strategy.value).alias("strategy"),
                    ma.col(pattern).alias("pattern"),
                )
            )
        else:  # ternary
            add(
                ColumnPlan(dimension.dimension_name, "value", "outcome", family, (dimension,),
                           (dimension.dimension_name,)),
                [family.regions(bound, region, index)],
            )

    _validate_columns(plans)
    cuts: dict[str, Relation] = {}
    named: dict[str, Relation] = {}
    for plan in plans:
        if plan.kind == "interval":
            cuts[plan.name] = plan.ordered_family().cuts(regions[plan.name])
        else:
            named[plan.name] = plan.family.value_pieces(regions[plan.name])
    return Boundaries(
        plans=tuple(plans),
        sources=bound.select(ma.col(BOUND_SCOPE).alias(SCOPE), ma.col(BOUND_UUID).alias(SOURCE_UUID)),
        regions=regions,
        cuts=cuts,
        named_values=named,
        pattern_conditions=concat(conditions) if conditions else _empty_conditions(bound),
    )


def classify_named_values(
    named_values: Relation, conditions: Relation, context_field: str
) -> Relation:
    """Classify a field's named values against its pattern conditions.

    Uses the one pattern operation that scores context values (``TruthyField.classify``):
    ``(scope, value, column, outcome)`` with outcome 1 on a match, -1 otherwise, and 0 for the
    wildcard piece (unknown).  ``named_values`` is a stage-a ``(scope, value, wildcard)``
    relation; ``conditions`` is ``pattern_conditions``.
    """
    field_conditions = conditions.filter(ma.col("context_field").eq(context_field)).select(
        "column", "strategy", "pattern"
    )
    outcome = (
        ma.when(ma.col(WILDCARD))
        .then(0)
        .otherwise(TruthyField.classify(ma.col("strategy"), ma.col(VALUE), ma.col("pattern")))
    )
    return named_values.cross_join(field_conditions).select(
        SCOPE, VALUE, "column", outcome.cast("int8").alias("outcome")
    )


# ---------------------------------------------------------------------------
# Stage b
# ---------------------------------------------------------------------------


def stage_b_pieces(boundaries: Boundaries) -> Pieces:
    """Stage b: pieces per field and scope."""
    by_plan: dict[str, Relation] = {}
    for plan in boundaries.plans:
        if plan.kind == "interval":
            by_plan[plan.name] = plan.ordered_family().pieces(boundaries.cuts[plan.name], plan.interval_columns())
        else:
            by_plan[plan.name] = boundaries.named_values[plan.name]
    return Pieces(by_plan)


# ---------------------------------------------------------------------------
# Stage c
# ---------------------------------------------------------------------------


def stage_c_coverage(boundaries: Boundaries, pieces: Pieces) -> Coverage:
    """Stage c: each rule's coverage per column and its covered cell rows."""
    by_plan: dict[str, Relation] = {}
    for plan in boundaries.plans:
        regions = boundaries.regions[plan.name]
        piece = pieces.by_plan[plan.name]
        dimensions = len(plan.dimensions)
        if plan.kind == "interval":
            by_plan[plan.name] = plan.ordered_family().interval_coverage(regions, piece, plan.interval_columns(), dimensions)
        else:
            by_plan[plan.name] = plan.family.value_coverage(regions, piece, dimensions).select(
                SCOPE, SOURCE_UUID, ma.col(VALUE).alias(plan.columns[0])
            )

    cell_columns = tuple(column for plan in boundaries.plans for column in plan.columns)
    if by_plan:
        coverages = [by_plan[plan.name] for plan in boundaries.plans]
        cells = coverages[0]
        for coverage in coverages[1:]:
            cells = cells.join(coverage, on=[SCOPE, SOURCE_UUID], how="inner")
    else:
        cells = boundaries.sources
    return Coverage(
        by_plan=by_plan,
        cell_coverage=cells,
        cell_columns=cell_columns,
        sources=boundaries.sources,
    )


# ---------------------------------------------------------------------------
# Stage d
# ---------------------------------------------------------------------------


def stage_d_membership(coverage: Coverage, reuse: Materializer = DIRECT) -> Membership:
    """Stage d: contributor words per covered cell, ``entry_sources_id`` per distinct tuple.

    A rule contributes once per covered cell however many derivations reach the cell, so the
    covered rows are made distinct on ``(scope, cell columns, source_uuid)`` first.
    ``covered``, the ordinals, the words and the word-tuple ids are each read more than once
    and so are reuse boundaries; the first retires the stage-a regions it was derived from.
    """
    cell_columns = coverage.cell_columns
    keys = (SCOPE, *cell_columns)
    covered = reuse.checkpoint(
        coverage.cell_coverage.select(*keys, SOURCE_UUID).unique(),
        replaces=coverage.cell_coverage,
    )
    ordinals = reuse.checkpoint(rule_ordinals(covered.select(SCOPE, SOURCE_UUID).unique()))
    words = word_count(ordinals, reuse.count_rows)
    # The lookup reads only the rules (a cheap leaf), never the covered plan, so plans that
    # reach it do not repeat that plan; it is empty exactly when there are no contributors.
    lookup = bit_lookup(coverage.sources if coverage.sources is not None else covered)
    cell_words = reuse.checkpoint(membership_words(covered, ordinals, words, keys, lookup))
    word_ids = reuse.checkpoint(word_tuple_ids(cell_words, words))
    cells = reuse.checkpoint(cell_entry_sources_ids(cell_words, word_ids, keys, words))
    return Membership(
        ordinals=ordinals,
        words=words,
        word_columns=tuple(word_column(index) for index in range(words)),
        cell_columns=cell_columns,
        cell_words=cell_words,
        word_ids=word_ids,
        cells=cells,
        lookup=lookup,
    )


# ---------------------------------------------------------------------------
# Stage e
# ---------------------------------------------------------------------------


def stage_e_entry_sources(
    validated: ValidatedRules, membership: Membership, reuse: Materializer = DIRECT
) -> EntrySourcesAndFolds:
    """Stage e: ``entry_sources`` from the words' bits, and each output folded per contributor set.

    Every contributor set holds each source rule once, so a rule contributes once to every
    cell sharing the set; no output exists for a cell no rule covers.
    """
    entry_sources = reuse.checkpoint(
        decode_entry_sources(
            membership.word_ids, membership.ordinals, membership.words, membership.lookup
        )
    )
    bound = _bound_rules(validated)
    folds: dict[str, list[Relation]] = {}
    for output in validated.source_metadata.outputs:
        scope = output.scope or "default"
        contributions = bound.select(
            ma.col(BOUND_SCOPE).alias(SCOPE),
            ma.col(BOUND_UUID).alias(SOURCE_UUID),
            ma.col(output.contribution_column).alias("a0001"),
        )
        contributors = entry_sources.filter(ma.col(SCOPE).eq(scope)).join(
            contributions, on=[SCOPE, SOURCE_UUID], how="inner"
        )
        folds.setdefault(output.output_name, []).append(
            fold_contributions(contributors, [output], [SCOPE, ENTRY_SOURCES_ID])
        )
    outputs = membership.word_ids.select(SCOPE, ENTRY_SOURCES_ID)
    for parts in folds.values():
        outputs = outputs.join(
            parts[0] if len(parts) == 1 else concat(parts),
            on=[SCOPE, ENTRY_SOURCES_ID],
            how="left",
        )
    return EntrySourcesAndFolds(entry_sources, outputs, tuple(folds))


# ---------------------------------------------------------------------------
# Stage f
# ---------------------------------------------------------------------------


def entry_ids(cells: Relation, keys: t.Sequence[str]) -> Relation:
    """``cells`` with ``entry_id``: the 0-based position of each cell sorted by ``keys``.

    Null keys place differently by backend (mountainash backlog #376), so each key is
    preceded by a presence flag that sorts nulls first on every backend.
    """
    order: list[str] = []
    flags = []
    for index, column in enumerate(keys):
        flag = f"__present_{index}"
        flags.append(ma.when(ma.col(column).is_null()).then(0).otherwise(1).alias(flag))
        order += [flag, column]
    numbered = cells.with_columns(*flags).with_columns(
        ma.col(keys[0]).row_number().over(order_by=order).alias("__rn")
    )
    return numbered.select(
        *cells.columns,
        (ma.col("__rn") - 1).cast("int64").alias(ENTRY_ID),  # type: ignore[attr-defined,operator]  # Mountainash #455
    )


def stage_f_entries(
    boundaries: Boundaries,
    membership: Membership,
    folded: EntrySourcesAndFolds,
) -> Emitted:
    """Stage f: ``entries``, ``entry_sources`` and ``pattern_conditions`` as emitted.

    ``entries`` is ``(entry_id, scope, cell columns..., entry_sources_id, output names...)``
    with one row per covered cell, numbered by sorted ``(scope, cell columns)``.
    """
    clash = sorted(set(folded.output_names) & {*RESERVED_COLUMNS, *membership.cell_columns})
    if clash:
        raise DecisionTableError(f"Output name {clash[0]!r} is also a table column or reserved")
    keys = (SCOPE, *membership.cell_columns)
    numbered = entry_ids(membership.cells, keys).join(
        folded.outputs, on=[SCOPE, ENTRY_SOURCES_ID], how="left"
    )
    entries = numbered.select(
        ENTRY_ID, *keys, ENTRY_SOURCES_ID, *folded.output_names
    ).sort(ENTRY_ID)
    return Emitted(entries, folded.entry_sources, boundaries.pattern_conditions)
