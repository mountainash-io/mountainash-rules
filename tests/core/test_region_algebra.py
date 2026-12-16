from decimal import Decimal

import pytest

from mountainash_rules.core import regions as r
from mountainash_rules.core.constants import DataType
from mountainash_rules.core.dimension import ContextField

INT = ContextField(name="n", data_type=DataType.INT, wildcard=-999)
DEC = ContextField(
    name="a", data_type=DataType.DECIMAL, precision=8, scale=2, rounding="half_to_even", wildcard=Decimal("-99.99")
)


def test_int_interval_minus_exclusions_uses_successor():
    view = r.family_view(INT)
    exclusions = r.ValueSet(frozenset({3, 4, 5}), excluded=True)
    assert r.is_empty(r.intersect([r.Interval(3, 5), exclusions], view), view) is True
    assert r.is_empty(r.intersect([r.Interval(3, 5), r.ValueSet(frozenset({3, 5}), excluded=True)], view), view) is False


def test_decimal_interval_minus_exclusions_uses_successor():
    view = r.family_view(DEC)
    inside = r.Interval(Decimal("1.00"), Decimal("1.02"))
    everything = r.ValueSet(frozenset({Decimal("1.00"), Decimal("1.01"), Decimal("1.02")}), True)
    assert r.is_empty(r.intersect([inside, everything], view), view) is True
    most = r.ValueSet(frozenset({Decimal("1.00"), Decimal("1.02")}), True)
    assert r.is_empty(r.intersect([inside, most], view), view) is False


def test_family_without_successor_degrades_to_unknown():
    class Broken:
        def successor(self, value):
            raise ValueError("no successor")

    region = r.intersect([r.Interval(3, 5), r.ValueSet(frozenset({3, 4}), True)], Broken())
    assert r.is_empty(region, Broken()) is None


def test_exclusions_without_a_family_are_undecidable():
    region = r.intersect([r.Interval(3, 5), r.ValueSet(frozenset({3, 4}), True)])
    assert r.is_empty(region) is None


def test_unbounded_interval_minus_finite_set_is_not_empty():
    region = r.intersect([r.Interval(None, 5), r.ValueSet(frozenset({1}), True)])
    assert r.is_empty(region, r.family_view(INT)) is False


@pytest.mark.parametrize(
    ("regions", "empty"),
    [
        ([r.Interval(3, 5), r.Interval(6, 9)], True),
        ([r.Interval(3, 5), r.Interval(5, 9)], False),
        ([r.Null(), r.ValueSet(frozenset({"EU"}))], True),
        ([r.Null(), r.Everything()], False),
        ([r.Null(), r.NotNull()], True),
        ([r.ValueSet(frozenset({"EU"})), r.ValueSet(frozenset({"EU"}), True)], True),
        ([r.Pattern("prefix", "EU-"), r.Pattern("prefix", "US-")], True),
        ([r.Pattern("prefix", "EU-"), r.Pattern("prefix", "x"), r.ValueSet(frozenset({"EU-1"}))], True),  # n-way
        ([r.Pattern("regex", "^EU"), r.Pattern("prefix", "EU-")], False),
        ([r.Pattern("regex", "^EU"), r.Pattern("prefix", "US-")], True),
        ([r.Pattern("regex", "^EU"), r.Null()], True),
        ([r.Pattern("regex", "^EU"), r.NotNull()], False),
    ],
)
def test_intersection_verdicts(regions, empty):
    assert r.is_empty(r.intersect(regions), None) is empty


def test_unknown_is_never_empty_and_pending_pairs_stay_unknown():
    assert r.is_empty(r.Unknown()) is None
    assert r.is_empty(r.intersect([r.Pattern("prefix", "EU-"), r.Interval(1, 2)])) is None


def test_a_definite_empty_dominates_a_pending_unknown_pair():
    regions = [r.Pattern("prefix", "EU-"), r.Interval(1, 2), r.ValueSet(frozenset())]
    assert r.is_empty(r.intersect(regions)) is True


def test_condition_pre_image_keeps_null_through_repeated_intersections():
    truthy = r.Condition("code", frozenset({1}), values=frozenset({"yes", "ok", None}))
    assert r.is_empty(r.intersect([truthy, r.ValueSet(frozenset({"no"}))])) is True
    assert r.is_empty(r.intersect([truthy, r.Pattern("prefix", "y")])) is False  # {yes} survives via the pre-image
    kept = r.intersect([truthy, r.Everything()])
    assert r.contains(kept, None) is True and r.contains(kept, "yes") is True
    again = r.intersect([kept, truthy])  # repeated n-way pull-back
    assert r.contains(again, None) is True and r.contains(again, "no") is False
    only_null = r.intersect([truthy, r.Null()])
    assert r.contains(only_null, None) is True and r.is_empty(only_null) is False
    assert r.contains(r.intersect([truthy, r.NotNull()]), None) is False
    null_only = r.Condition("code", frozenset({1}), values=frozenset({None}))
    assert r.is_empty(r.intersect([null_only, r.NotNull()])) is True
    assert r.is_empty(r.intersect([null_only, r.Null()])) is False


def test_finite_conditions_with_disjoint_pre_images_are_empty():
    yes = r.Condition("code", frozenset({1}), values=frozenset({"yes", "ok"}))
    no = r.Condition("code", frozenset({-1}), values=frozenset({"no"}))
    assert r.is_empty(r.intersect([yes, no])) is True
    assert r.is_empty(r.intersect([yes, yes])) is False


def test_conditions_with_the_same_predicate_intersect_on_outcomes():
    up = r.Condition("col", frozenset({1}), outcome_of=lambda v: v)
    down = r.Condition("col", frozenset({-1}), outcome_of=lambda v: v)
    assert r.is_empty(r.intersect([up, down])) is True
    assert r.is_empty(r.intersect([up, up])) is False
    other = r.Condition("different", frozenset({1}), outcome_of=lambda v: v)
    assert r.is_empty(r.intersect([up, other])) is None


def test_plain_regex_is_decided_and_character_class_is_unknown():
    assert r.is_empty(r.intersect([r.Pattern("regex", "^EU"), r.ValueSet(frozenset({"US-1"}))])) is True
    assert r.is_empty(r.intersect([r.Pattern("regex", "^EU"), r.ValueSet(frozenset({"EU-1"}))])) is False
    assert r.is_empty(r.intersect([r.Pattern("regex", "^[A-Z]"), r.ValueSet(frozenset({"EU"}))])) is None
