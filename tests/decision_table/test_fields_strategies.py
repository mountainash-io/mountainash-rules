"""Plan 2 Task 1: region vocabulary, field families and one class per strategy."""

from __future__ import annotations

import pytest

from mountainash_rules.core.constants import DataType, MatchStrategy
from mountainash_rules.core.dimension import ContextField, Dimension, DimensionsMetadata
from mountainash_rules.core.errors import StrategyError
from mountainash_rules.core.strategies import map_presence, map_truthy, outcome_field, strategy_for
from mountainash_rules.decision_table.errors import DecisionTableError
from mountainash_rules.core.lowering import (
    AnyValue,
    Bounds,
    Matches,
    Members,
    Negation,
    Outcome,
    Point,
    Unsatisfiable,
    any_value,
    bounds,
    matches,
    members,
    negation,
    outcome,
    point,
    unsatisfiable,
)
from mountainash_rules.decision_table.fields import (
    OrderedField,
    TruthyField,
    UnorderedField,
    family_for,
)
from mountainash_rules.decision_table.stages import stage_a_boundaries

from tests.decision_table.construction_support import (
    captured_rules,
    cell_sources,
    rows,
    run_stages,
)

INT_MIN, INT_MAX = -2147483648, 2147483647

TERM = ContextField(name="term", data_type=DataType.INT, wildcard=None, wildcard_declared=True)
REGION = ContextField(name="region", data_type=DataType.STR, wildcard="*")
VIP = ContextField(name="vip", data_type=DataType.BOOL, wildcard=None, wildcard_declared=True)
CODE = ContextField(
    name="code",
    data_type=DataType.STR,
    wildcard="*",
    truthy={"yes": 1, "no": -1, "maybe": 0},
)


def dimension(strategy, field, name=None, **kwargs):
    if strategy is MatchStrategy.RANGE:
        kwargs.setdefault("range_min_field", "lo")
        kwargs.setdefault("range_max_field", "hi")
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        fields=(field,),
        dimensions=(
            Dimension(
                dimension_name=name or field.name,
                context_field=field.name,
                match_strategy=strategy,
                **kwargs,
            ),
        ),
    )
    return metadata.dimensions[0]


# ---------------------------------------------------------------------------
# Shared vocabulary and families
# ---------------------------------------------------------------------------


def test_region_vocabulary_constructors_build_the_shared_regions():
    assert point(3) == Point(3, False)
    assert bounds(1, 5) == Bounds(1, 5, False, False)
    assert bounds(10) == Bounds(10, None, False, False)
    assert any_value() == AnyValue()
    assert matches("^a", MatchStrategy.REGEX) == Matches("^a", MatchStrategy.REGEX, False)
    assert outcome(-1) == Outcome(-1, False, None)
    assert members(["a", "b"]) == Members(["a", "b"], False)
    assert negation(point("US")) == Negation(Point("US", False))
    assert unsatisfiable("empty") == Unsatisfiable("empty")


@pytest.mark.parametrize(
    ("family_class", "field"),
    [(OrderedField, TERM), (UnorderedField, REGION), (TruthyField, CODE)],
)
def test_every_family_builds_the_same_vocabulary(family_class, field):
    family = family_class(field)
    assert family.point(1) == point(1)
    assert family.bounds(1, 2) == bounds(1, 2)
    assert family.any_value() == any_value()
    assert family.matches("p") == matches("p")
    assert family.unsatisfiable("x") == unsatisfiable("x")


def test_ordered_family_interprets_point_interval_and_everything_as_closed_intervals():
    family = OrderedField(TERM)

    assert family.interpret(point(3)) == Bounds(3, 3, False, False)
    assert family.interpret(bounds(1, 5)) == Bounds(1, 5, False, False)
    assert family.interpret(any_value()) == Bounds(None, None)
    assert (family.minimum, family.maximum) == (INT_MIN, INT_MAX)
    with pytest.raises(DecisionTableError):
        family.interpret(matches("p"))


def test_unordered_family_interprets_point_and_everything_as_named_value_and_wildcard():
    family = UnorderedField(REGION)

    assert family.interpret(point("EU")) == point("EU")
    assert family.interpret(point("*", wildcard=True)) == any_value()
    assert family.interpret(any_value()) == any_value()
    assert family.interpret(members(["EU", "US"])) == members(["EU", "US"])
    for not_applicable in (bounds(1, 2), matches("p"), outcome(1)):
        with pytest.raises(DecisionTableError):
            family.interpret(not_applicable)


def test_truthy_family_interprets_patterns_and_outcomes_as_required_ternaries():
    family = TruthyField(CODE)
    condition = matches("^a", MatchStrategy.REGEX)

    assert family.interpret(condition) == Outcome(1, False, condition)
    assert family.interpret(outcome(-1)) == outcome(-1)
    assert family.interpret(any_value()) == outcome(0)
    for not_applicable in (point("a"), bounds(1, 2)):
        with pytest.raises(DecisionTableError):
            family.interpret(not_applicable)
    with pytest.raises(DecisionTableError):
        family.interpret(outcome(2))


def test_families_report_structurally_empty_regions_through_the_shared_interface():
    ordered = OrderedField(TERM)

    assert isinstance(ordered.interpret(bounds(5, 1)), Unsatisfiable)
    assert isinstance(ordered.interpret(members([])), Unsatisfiable)


def test_families_reject_data_types_they_do_not_interpret():
    floating = ContextField(name="ratio", data_type=DataType.FLOAT)

    for family_class, field in (
        (OrderedField, floating),  # FLOAT ordered dimensions are rejected
        (OrderedField, REGION),  # STR/BOOL use the unordered family
        (OrderedField, VIP),
        (UnorderedField, TERM),
        (UnorderedField, floating),
    ):
        with pytest.raises(DecisionTableError):
            family_class(field)


def test_family_selection_follows_strategy_and_data_type():
    cases = [
        (MatchStrategy.EXACT, TERM, OrderedField),
        (MatchStrategy.NOT_EQUAL, TERM, OrderedField),
        (MatchStrategy.EXACT, REGION, UnorderedField),
        (MatchStrategy.EXACT, VIP, UnorderedField),
        (MatchStrategy.REGEX, REGION, TruthyField),
        (MatchStrategy.PRESENCE, TERM, TruthyField),
        (MatchStrategy.TRUTHY, CODE, TruthyField),
        (MatchStrategy.OUTCOME, TERM, TruthyField),
    ]
    for strategy, field, expected in cases:
        kwargs = {"regex_pattern": "x"} if strategy is MatchStrategy.CONTEXT_REGEX else {}
        assert type(family_for(dimension(strategy, field, **kwargs))) is expected


def test_table_columns_and_dimensions_are_derived_from_the_definitions():
    ordered = strategy_for(MatchStrategy.EXACT).entry_dimension(dimension(MatchStrategy.EXACT, TERM))
    assert OrderedField(TERM).entry_columns("term") == ("term__lo", "term__hi")
    assert (ordered.match_strategy, ordered.range_min_field, ordered.range_max_field) == (
        MatchStrategy.RANGE,
        "term__lo",
        "term__hi",
    )

    unordered = strategy_for(MatchStrategy.EXACT).entry_dimension(dimension(MatchStrategy.EXACT, REGION))
    assert UnorderedField(REGION).entry_columns("region") == ("region",)
    assert unordered.match_strategy is MatchStrategy.EXACT
    negated = strategy_for(MatchStrategy.NOT_EQUAL).entry_dimension(
        dimension(MatchStrategy.NOT_EQUAL, REGION, name="region_ne")
    )
    assert (negated.match_strategy, negated.resolved_rule_field) == (
        MatchStrategy.NOT_EQUAL,
        "region_ne",
    )
    excluded = strategy_for(MatchStrategy.SET_EXCLUSION).entry_dimension(
        dimension(MatchStrategy.SET_EXCLUSION, REGION, name="regions_ne")
    )
    assert excluded.match_strategy is MatchStrategy.SET_EXCLUSION

    truthy = strategy_for(MatchStrategy.TRUTHY).entry_dimension(dimension(MatchStrategy.TRUTHY, CODE, name="code_truthy"))
    assert truthy.match_strategy is MatchStrategy.OUTCOME
    assert truthy.resolved_rule_field == "code_truthy"
    assert truthy.context_field == outcome_field("code_truthy")
    assert strategy_for(MatchStrategy.REGEX).entry_dimension(dimension(MatchStrategy.REGEX, REGION)) is None


# ---------------------------------------------------------------------------
# Column plans of the definitions
# ---------------------------------------------------------------------------


def _schema(*columns):
    return {column: dtype for column, dtype in columns}


PLANS = [
    (MatchStrategy.EXACT, TERM, {}, "positive", Point),
    (MatchStrategy.NOT_EQUAL, REGION, {}, "negation", Negation),
    (MatchStrategy.SET_MEMBERSHIP, REGION, {}, "positive", Members),
    (MatchStrategy.SET_EXCLUSION, REGION, {}, "negation", Negation),
    (MatchStrategy.RANGE, TERM, {}, "positive", Bounds),
    (MatchStrategy.MIN, TERM, {}, "positive", Bounds),
    (MatchStrategy.MAX, TERM, {}, "positive", Bounds),
    (MatchStrategy.REGEX, REGION, {}, "pattern", Matches),
    (MatchStrategy.PREFIX, REGION, {}, "pattern", Matches),
    (MatchStrategy.SUFFIX, REGION, {}, "pattern", Matches),
    (MatchStrategy.CONTAINS, REGION, {}, "pattern", Matches),
    (MatchStrategy.CONTEXT_REGEX, REGION, {"regex_pattern": "[0-9]+"}, "pattern", Matches),
    (MatchStrategy.TRUTHY, CODE, {}, "ternary", Outcome),
    (MatchStrategy.PRESENCE, REGION, {}, "ternary", Outcome),
    (MatchStrategy.OUTCOME, TERM, {}, "ternary", Outcome),
]


@pytest.mark.parametrize(
    ("strategy", "field", "kwargs", "kind", "lowered_type"), PLANS, ids=[case[0].value for case in PLANS]
)
def test_each_definition_plans_a_representative_dimension_into_the_shared_vocabulary(
    strategy, field, kwargs, kind, lowered_type
):
    import polars as pl

    dim = dimension(strategy, field, **kwargs)
    dtypes = {"lo": pl.Int64, "hi": pl.Int64}
    schema = {
        column: dtypes.get(column, pl.List(pl.Utf8) if strategy in (MatchStrategy.SET_MEMBERSHIP, MatchStrategy.SET_EXCLUSION) else pl.Utf8 if field.data_type is DataType.STR else pl.Int64)
        for column in strategy_for(strategy).operand_columns(dim)
    }
    plan = strategy_for(strategy).column_plan(dim, schema)

    assert plan.kind == kind and type(plan.lowered) is lowered_type
    assert plan.ternary is (kind in ("ternary", "pattern"))
    assert type(family_for(dim)) is (TruthyField if plan.ternary else OrderedField if field is TERM else UnorderedField)
    if lowered_type is Matches:
        assert plan.lowered.strategy is strategy


def test_unmapped_truthy_and_presence_values_are_rejected():
    with pytest.raises(StrategyError):
        map_truthy(CODE, "unmapped")
    with pytest.raises(StrategyError):
        map_presence("MAYBE_NULL")
    assert map_truthy(CODE, "yes") == 1 and map_presence("IS_NOT_NULL") == -1


def test_context_regex_without_a_pattern_is_a_strategy_error():
    dim = dimension(MatchStrategy.CONTEXT_REGEX, REGION, regex_pattern="x").model_copy(update={"regex_pattern": None})
    with pytest.raises(StrategyError, match="regex_pattern"):
        strategy_for(MatchStrategy.CONTEXT_REGEX).column_plan(dim, {})


def test_a_definition_error_surfaces_as_a_decision_table_error_at_the_stage_boundary(backend_name, monkeypatch):
    def refuse(self, dim, schema):
        raise StrategyError("refused by the definition")

    monkeypatch.setattr(type(strategy_for(MatchStrategy.EXACT)), "column_plan", refuse)
    metadata = DimensionsMetadata(
        fields=(REGION,),
        dimensions=(dimension(MatchStrategy.EXACT, REGION),),
        uuid_column="rule_id",
    )
    with pytest.raises(DecisionTableError, match="refused by the definition"):
        stage_a_boundaries(captured_rules(backend_name, {"rule_id": ["r"], "region": ["EU"]}, metadata))


# ---------------------------------------------------------------------------
# Strategies lowered relationally on both backends
# ---------------------------------------------------------------------------


def single_dimension_regions(backend_name, field, strategy, data, **kwargs):
    dim = Dimension(
        dimension_name="d", context_field=field.name, match_strategy=strategy, **kwargs
    )
    metadata = DimensionsMetadata(uuid_column="rule_id", fields=(field,), dimensions=(dim,))
    boundaries = stage_a_boundaries(captured_rules(backend_name, data, metadata))
    return boundaries, {plan.name: boundaries.regions[plan.name] for plan in boundaries.plans}


def interval_rows(regions):
    return rows(regions, "source_uuid", "__r_lo", "__r_hi")


def test_ordered_strategies_lower_to_closed_intervals(backend_name):
    _, regions = single_dimension_regions(
        backend_name,
        TERM,
        MatchStrategy.EXACT,
        {"rule_id": ["exact", "wild"], "d": [3, None]},
    )
    assert interval_rows(regions["term"]) == [("exact", 3, 3), ("wild", INT_MIN, INT_MAX)]

    _, regions = single_dimension_regions(
        backend_name,
        TERM,
        MatchStrategy.RANGE,
        {"rule_id": ["r", "open_hi", "wild"], "lo": [1, 4, None], "hi": [5, None, None]},
        range_min_field="lo",
        range_max_field="hi",
    )
    assert interval_rows(regions["term"]) == [
        ("open_hi", 4, INT_MAX),
        ("r", 1, 5),
        ("wild", INT_MIN, INT_MAX),
    ]

    _, regions = single_dimension_regions(
        backend_name, TERM, MatchStrategy.MIN, {"rule_id": ["m", "w"], "d": [10, None]}
    )
    assert interval_rows(regions["term"]) == [("m", 10, INT_MAX), ("w", INT_MIN, INT_MAX)]

    _, regions = single_dimension_regions(
        backend_name, TERM, MatchStrategy.MAX, {"rule_id": ["m", "w"], "d": [5, None]}
    )
    assert interval_rows(regions["term"]) == [("m", INT_MIN, 5), ("w", INT_MIN, INT_MAX)]


def test_ordered_set_membership_is_a_union_of_one_point_intervals(backend_name):
    _, regions = single_dimension_regions(
        backend_name,
        TERM,
        MatchStrategy.SET_MEMBERSHIP,
        {"rule_id": ["s", "empty", "wild"], "d": [[3, 1, 3], [], None]},
    )
    assert interval_rows(regions["term"]) == [
        ("s", 1, 1),
        ("s", 3, 3),
        ("wild", INT_MIN, INT_MAX),
    ]


def test_unordered_strategies_lower_to_named_values_and_the_wildcard(backend_name):
    _, regions = single_dimension_regions(
        backend_name, REGION, MatchStrategy.EXACT, {"rule_id": ["eu", "any"], "d": ["EU", "*"]}
    )
    assert rows(regions["region"], "source_uuid", "value", "wildcard") == [
        ("any", "*", True),
        ("eu", "EU", False),
    ]

    _, regions = single_dimension_regions(
        backend_name,
        VIP,
        MatchStrategy.EXACT,
        {"rule_id": ["yes", "no", "any"], "d": [True, False, None]},
    )
    assert rows(regions["vip"], "source_uuid", "value", "wildcard") == [
        ("any", None, True),
        ("no", False, False),
        ("yes", True, False),
    ]

    _, regions = single_dimension_regions(
        backend_name,
        REGION,
        MatchStrategy.SET_MEMBERSHIP,
        {"rule_id": ["s", "any"], "d": [["US", "EU"], ["*"]]},
    )
    assert rows(regions["region"], "source_uuid", "value", "wildcard") == [
        ("any", "*", True),
        ("s", "EU", False),
        ("s", "US", False),
    ]


def test_negation_strategies_lower_to_their_own_value_columns(backend_name):
    boundaries, regions = single_dimension_regions(
        backend_name,
        REGION,
        MatchStrategy.NOT_EQUAL,
        {"rule_id": ["ne", "any"], "d": ["US", "*"]},
    )
    plan = boundaries.plans[0]
    assert (plan.name, plan.role, plan.columns) == ("d", "negation", ("d",))
    assert rows(regions["d"], "source_uuid", "value", "wildcard") == [
        ("any", "*", True),
        ("ne", "US", False),
    ]

    _, regions = single_dimension_regions(
        backend_name,
        TERM,
        MatchStrategy.SET_EXCLUSION,
        {"rule_id": ["ne", "any"], "d": [[9, 7, 9], None]},
    )
    assert rows(regions["d"], "source_uuid", "value", "wildcard") == [
        ("any", None, True),
        ("ne", (7, 9), False),
    ]


def test_truthy_presence_and_outcome_lower_to_int8_required_outcomes(backend_name):
    _, regions = single_dimension_regions(
        backend_name,
        CODE,
        MatchStrategy.TRUTHY,
        {"rule_id": ["y", "n", "m", "any"], "d": ["yes", "no", "maybe", "*"]},
    )
    assert rows(regions["d"], "source_uuid", "value", "wildcard") == [
        ("any", 0, True),
        ("m", 0, True),
        ("n", -1, False),
        ("y", 1, False),
    ]

    _, regions = single_dimension_regions(
        backend_name,
        REGION,
        MatchStrategy.PRESENCE,
        {"rule_id": ["null", "present", "any"], "d": ["IS_NULL", "IS_NOT_NULL", "*"]},
    )
    assert rows(regions["d"], "source_uuid", "value", "wildcard") == [
        ("any", 0, True),
        ("null", 1, False),
        ("present", -1, False),
    ]

    _, regions = single_dimension_regions(
        backend_name,
        TERM,
        MatchStrategy.OUTCOME,
        {"rule_id": ["a", "b", "c"], "d": [-1, 0, 1]},
    )
    assert rows(regions["d"], "source_uuid", "value", "wildcard") == [
        ("a", -1, False),
        ("b", 0, True),
        ("c", 1, False),
    ]


@pytest.mark.parametrize(
    "strategy",
    [MatchStrategy.REGEX, MatchStrategy.PREFIX, MatchStrategy.SUFFIX, MatchStrategy.CONTAINS],
)
def test_pattern_strategies_produce_ternary_conditions_on_a_truthy_field(backend_name, strategy):
    boundaries, regions = single_dimension_regions(
        backend_name,
        REGION,
        strategy,
        {"rule_id": ["b", "a", "any"], "d": ["pb", "pa", "*"]},
    )

    assert [(p.name, p.kind, p.role, type(p.family).__name__) for p in boundaries.plans] == [
        ("d__pattern_0", "value", "outcome", "TruthyField"),
        ("d__pattern_1", "value", "outcome", "TruthyField"),
    ]
    assert rows(regions["d__pattern_0"], "source_uuid", "value") == [("a", 1), ("any", 0), ("b", 0)]
    assert rows(regions["d__pattern_1"], "source_uuid", "value") == [("a", 0), ("any", 0), ("b", 1)]
    assert rows(boundaries.pattern_conditions) == [
        ("d__pattern_0", "region", strategy.value, "pa"),
        ("d__pattern_1", "region", strategy.value, "pb"),
    ]


def test_context_regex_is_one_static_condition_required_by_every_rule(backend_name):
    boundaries, regions = single_dimension_regions(
        backend_name,
        REGION,
        MatchStrategy.CONTEXT_REGEX,
        {"rule_id": ["a", "b"]},
        regex_pattern="[0-9]+",
    )
    assert [plan.columns for plan in boundaries.plans] == [("d",)]
    assert rows(regions["d"], "source_uuid", "value") == [("a", 1), ("b", 1)]
    assert rows(boundaries.pattern_conditions) == [("d", "region", "context_regex", "[0-9]+")]


# ---------------------------------------------------------------------------
# Type-selected behaviour and mixed strategies on one field
# ---------------------------------------------------------------------------


def test_type_selects_the_family_and_column_kind(backend_name):
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        fields=(TERM, REGION, VIP, CODE),
        dimensions=(
            Dimension(dimension_name="term", context_field="term", match_strategy=MatchStrategy.EXACT),
            Dimension(dimension_name="region", context_field="region", match_strategy=MatchStrategy.EXACT),
            Dimension(dimension_name="vip", context_field="vip", match_strategy=MatchStrategy.EXACT),
            Dimension(dimension_name="code_rx", context_field="code", rule_field="rx", match_strategy=MatchStrategy.REGEX),
        ),
    )
    data = {"rule_id": ["a"], "term": [3], "region": ["EU"], "vip": [True], "rx": ["^c"]}
    boundaries = stage_a_boundaries(captured_rules(backend_name, data, metadata))

    assert [(p.name, p.kind, p.columns, type(p.family).__name__) for p in boundaries.plans] == [
        ("term", "interval", ("term__lo", "term__hi"), "OrderedField"),
        ("region", "value", ("region",), "UnorderedField"),
        ("vip", "value", ("vip",), "UnorderedField"),
        ("code_rx__pattern_0", "value", ("code_rx__pattern_0",), "TruthyField"),
    ]
    assert rows(boundaries.regions["term"], "__r_lo", "__r_hi") == [(3, 3)]
    assert rows(boundaries.regions["region"], "value", "wildcard") == [("EU", False)]
    assert rows(boundaries.regions["vip"], "value", "wildcard") == [(True, False)]


def test_same_field_mixed_strategies_cover_each_rule_independently(backend_name):
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        fields=(TERM,),
        dimensions=(
            Dimension(dimension_name="t_range", context_field="term", match_strategy=MatchStrategy.RANGE,
                      range_min_field="lo", range_max_field="hi"),
            Dimension(dimension_name="t_exact", context_field="term", match_strategy=MatchStrategy.EXACT),
            Dimension(dimension_name="t_min", context_field="term", match_strategy=MatchStrategy.MIN),
        ),
    )
    data = {
        "rule_id": ["T1", "T2", "T3"],
        "lo": [1, None, None],
        "hi": [5, None, None],
        "t_exact": [None, 3, None],
        "t_min": [None, None, 10],
    }
    validated = captured_rules(backend_name, data, metadata)
    _, pieces, coverage = run_stages(validated)

    assert coverage.cell_columns == ("term__lo", "term__hi")
    assert cell_sources(coverage) == {
        ("default", 1, 2): frozenset({"T1"}),
        ("default", 3, 3): frozenset({"T1", "T2"}),
        ("default", 4, 5): frozenset({"T1"}),
        ("default", 10, INT_MAX): frozenset({"T3"}),
    }
