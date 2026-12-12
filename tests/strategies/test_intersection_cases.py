"""Hand-listed intersection verdicts: decidable empty pairs are reported empty, undecidable pairs stay Unknown."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal as D

import pytest

from mountainash_rules.core import regions as reg
from mountainash_rules.core.constants import DataType, MatchStrategy as M
from mountainash_rules.core.dimension import ContextField, Dimension, DimensionsMetadata
from mountainash_rules.core.strategies import strategy_for

STR = ContextField(name="region", data_type=DataType.STR, wildcard="*")
TAGN = ContextField(name="tag", data_type=DataType.STR, wildcard=None, wildcard_declared=True)
INTM = ContextField(name="n", data_type=DataType.INT, wildcard=-999)
TRUTHY = ContextField(name="code", data_type=DataType.STR, wildcard="*", truthy={"yes": 1, "no": -1, "ok": 1})
DEC_E = ContextField(
    name="d", data_type=DataType.DECIMAL, precision=16, scale=2, rounding="half_to_even", wildcard=None, wildcard_declared=True
)
WHEN = ContextField(
    name="w", data_type=DataType.DATETIME, datetime_unit="s", timezone="naive", wildcard=None, wildcard_declared=True
)


def _region(field, strategy, *cells, role="engine", **kwargs):
    extra = (
        {"range_min_field": "lo", "range_max_field": "hi"}
        if strategy is M.RANGE
        else {}
        if strategy is M.CONTEXT_REGEX
        else {"rule_field": "x"}
    )
    dimension = Dimension(dimension_name="x", context_field=field.name, match_strategy=strategy, **extra, **kwargs)
    bound = DimensionsMetadata(fields=(field,), dimensions=(dimension,)).dimensions[0]
    return strategy_for(strategy).region(bound, cells, role)


def _verdict(field, *regions):
    view = reg.family_view(field)
    return reg.is_empty(reg.intersect(list(regions), view), view)


def _str(strategy, *cells, **kwargs):
    return _region(STR, strategy, *cells, **kwargs)


EMPTY, NONEMPTY, UNKNOWN = True, False, None
T0 = dt.datetime(2024, 1, 1, 12, 0, 0)
SUB = T0.replace(microsecond=500000)

CASES = [
    # exact / prefix / presence over one STR field
    ("EXACT EU-1 + PREFIX US-", STR, [lambda: _str(M.EXACT, "EU-1"), lambda: _str(M.PREFIX, "US-")], EMPTY),
    ("EXACT EU-1 + PREFIX EU-", STR, [lambda: _str(M.EXACT, "EU-1"), lambda: _str(M.PREFIX, "EU-")], NONEMPTY),
    ("PREFIX EU- + PREFIX US-", STR, [lambda: _str(M.PREFIX, "EU-"), lambda: _str(M.PREFIX, "US-")], EMPTY),
    ("PREFIX EU- + PREFIX EU-1", STR, [lambda: _str(M.PREFIX, "EU-"), lambda: _str(M.PREFIX, "EU-1")], NONEMPTY),
    ("IS_NULL alone", STR, [lambda: _str(M.PRESENCE, "IS_NULL")], NONEMPTY),
    ("EXACT EU + IS_NULL", STR, [lambda: _str(M.EXACT, "EU"), lambda: _str(M.PRESENCE, "IS_NULL")], EMPTY),
    ("wildcard + IS_NULL", STR, [lambda: _str(M.EXACT, "*"), lambda: _str(M.PRESENCE, "IS_NULL")], NONEMPTY),
    ("IS_NULL + IS_NOT_NULL", STR, [lambda: _str(M.PRESENCE, "IS_NULL"), lambda: _str(M.PRESENCE, "IS_NOT_NULL")], EMPTY),
    ("EXACT EU + IS_NOT_NULL", STR, [lambda: _str(M.EXACT, "EU"), lambda: _str(M.PRESENCE, "IS_NOT_NULL")], NONEMPTY),
    ("PREFIX US- + IS_NULL", STR, [lambda: _str(M.PREFIX, "US-"), lambda: _str(M.PRESENCE, "IS_NULL")], EMPTY),
    ("PREFIX US- + IS_NOT_NULL", STR, [lambda: _str(M.PREFIX, "US-"), lambda: _str(M.PRESENCE, "IS_NOT_NULL")], NONEMPTY),
    (
        "PREFIX EU- + PREFIX x + EXACT EU-1 (n-way)",
        STR,
        [lambda: _str(M.PREFIX, "EU-"), lambda: _str(M.PREFIX, "x"), lambda: _str(M.EXACT, "EU-1")],
        EMPTY,
    ),
    # sets and negations
    ("SET_MEMBERSHIP {EU} + SET_EXCLUSION {EU}", STR, [lambda: _str(M.SET_MEMBERSHIP, ["EU"]), lambda: _str(M.SET_EXCLUSION, ["EU"])], EMPTY),
    ("NOT_EQUAL EU + EXACT EU", STR, [lambda: _str(M.NOT_EQUAL, "EU"), lambda: _str(M.EXACT, "EU")], EMPTY),
    ("SET_EXCLUSION [] alone is universal over values", STR, [lambda: _str(M.SET_EXCLUSION, [])], NONEMPTY),
    ("SET_EXCLUSION [] + EXACT EU", STR, [lambda: _str(M.SET_EXCLUSION, []), lambda: _str(M.EXACT, "EU")], NONEMPTY),
    ("SET_EXCLUSION [] + SET_MEMBERSHIP []", STR, [lambda: _str(M.SET_EXCLUSION, []), lambda: _str(M.SET_MEMBERSHIP, [])], EMPTY),
    ("SET_MEMBERSHIP {EU,US} + EXACT US", STR, [lambda: _str(M.SET_MEMBERSHIP, ["EU", "US"]), lambda: _str(M.EXACT, "US")], NONEMPTY),
    ("SET_MEMBERSHIP {EU} + NOT_EQUAL EU", STR, [lambda: _str(M.SET_MEMBERSHIP, ["EU"]), lambda: _str(M.NOT_EQUAL, "EU")], EMPTY),
    ("SET_EXCLUSION {EU} + NOT_EQUAL US", STR, [lambda: _str(M.SET_EXCLUSION, ["EU"]), lambda: _str(M.NOT_EQUAL, "US")], NONEMPTY),
    ("NOT_EQUAL EU + NOT_EQUAL EU", STR, [lambda: _str(M.NOT_EQUAL, "EU"), lambda: _str(M.NOT_EQUAL, "EU")], NONEMPTY),
    ("SET_MEMBERSHIP [] alone", STR, [lambda: _str(M.SET_MEMBERSHIP, [])], EMPTY),
    ("SET_MEMBERSHIP ['*'] is the wildcard", STR, [lambda: _str(M.SET_MEMBERSHIP, ["*"]), lambda: _str(M.EXACT, "EU")], NONEMPTY),
    ("SET_EXCLUSION ['*'] is the wildcard", STR, [lambda: _str(M.SET_EXCLUSION, ["*"]), lambda: _str(M.EXACT, "EU")], NONEMPTY),
    (
        "whole-list null is the wildcard when null is declared",
        TAGN,
        [lambda: _region(TAGN, M.SET_MEMBERSHIP, None), lambda: _region(TAGN, M.EXACT, "x")],
        NONEMPTY,
    ),
    (
        "SET_MEMBERSHIP {x} + IS_NULL",
        TAGN,
        [lambda: _region(TAGN, M.SET_MEMBERSHIP, ["x"]), lambda: _region(TAGN, M.PRESENCE, "IS_NULL")],
        EMPTY,
    ),
    (
        "SET_EXCLUSION {x} + IS_NULL (an exclusion holds no null)",
        TAGN,
        [lambda: _region(TAGN, M.SET_EXCLUSION, ["x"]), lambda: _region(TAGN, M.PRESENCE, "IS_NULL")],
        EMPTY,
    ),
    (
        "SET_EXCLUSION {x} + IS_NOT_NULL",
        TAGN,
        [lambda: _region(TAGN, M.SET_EXCLUSION, ["x"]), lambda: _region(TAGN, M.PRESENCE, "IS_NOT_NULL")],
        NONEMPTY,
    ),
    # context regex
    ("CONTEXT_REGEX ^EU + EXACT EU-1", STR, [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.EXACT, "EU-1")], NONEMPTY),
    ("CONTEXT_REGEX ^EU + EXACT US-1", STR, [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.EXACT, "US-1")], EMPTY),
    ("CONTEXT_REGEX ^[A-Z] + EXACT EU", STR, [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^[A-Z]"), lambda: _str(M.EXACT, "EU")], UNKNOWN),
    (
        "CONTEXT_REGEX ^EU + SET_MEMBERSHIP {EU-1, US-1}",
        STR,
        [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.SET_MEMBERSHIP, ["EU-1", "US-1"])],
        NONEMPTY,
    ),
    (
        "CONTEXT_REGEX ^EU + SET_MEMBERSHIP {US-1}",
        STR,
        [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.SET_MEMBERSHIP, ["US-1"])],
        EMPTY,
    ),
    (
        "CONTEXT_REGEX ^EU + CONTEXT_REGEX ^EU (identical)",
        STR,
        [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU")],
        NONEMPTY,
    ),
    (
        "CONTEXT_REGEX ^EU + CONTEXT_REGEX ^US (no regex algebra)",
        STR,
        [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.CONTEXT_REGEX, regex_pattern="^US")],
        UNKNOWN,
    ),
    ("CONTEXT_REGEX ^EU + NOT_EQUAL EU", STR, [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.NOT_EQUAL, "EU")], UNKNOWN),
    (
        "CONTEXT_REGEX ^EU + SET_EXCLUSION {EU}",
        STR,
        [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.SET_EXCLUSION, ["EU"])],
        UNKNOWN,
    ),
    ("CONTEXT_REGEX ^EU + PREFIX EU- (exact ^literal)", STR, [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.PREFIX, "EU-")], NONEMPTY),
    ("CONTEXT_REGEX ^EU + PREFIX US- (exact ^literal)", STR, [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.PREFIX, "US-")], EMPTY),
    ("CONTEXT_REGEX ^EU$ + PREFIX EU-", STR, [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU$"), lambda: _str(M.PREFIX, "EU-")], UNKNOWN),
    ("CONTEXT_REGEX ^EU + IS_NULL", STR, [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.PRESENCE, "IS_NULL")], EMPTY),
    ("CONTEXT_REGEX ^EU + IS_NOT_NULL", STR, [lambda: _str(M.CONTEXT_REGEX, regex_pattern="^EU"), lambda: _str(M.PRESENCE, "IS_NOT_NULL")], NONEMPTY),
    ("REGEX ^EU + EXACT US-1", STR, [lambda: _str(M.REGEX, "^EU"), lambda: _str(M.EXACT, "US-1")], EMPTY),
    ("REGEX ^[A-Z] + EXACT EU", STR, [lambda: _str(M.REGEX, "^[A-Z]"), lambda: _str(M.EXACT, "EU")], UNKNOWN),
    # INT ranges and the successor path
    ("INT RANGE [3,5] + RANGE [6,9]", INTM, [lambda: _region(INTM, M.RANGE, 3, 5), lambda: _region(INTM, M.RANGE, 6, 9)], EMPTY),
    ("INT RANGE [3,5] + RANGE [5,9]", INTM, [lambda: _region(INTM, M.RANGE, 3, 5), lambda: _region(INTM, M.RANGE, 5, 9)], NONEMPTY),
    ("INT RANGE [7,3] is reversed", INTM, [lambda: _region(INTM, M.RANGE, 7, 3)], EMPTY),
    ("INT RANGE [-999, 5] marker lower bound is unbounded", INTM, [lambda: _region(INTM, M.RANGE, -999, 5), lambda: _region(INTM, M.MIN, 6)], EMPTY),
    ("INT MIN 4 + MAX 3", INTM, [lambda: _region(INTM, M.MIN, 4), lambda: _region(INTM, M.MAX, 3)], EMPTY),
    ("INT MIN 3 + MAX 3", INTM, [lambda: _region(INTM, M.MIN, 3), lambda: _region(INTM, M.MAX, 3)], NONEMPTY),
    (
        "INT RANGE [3,5] + SET_EXCLUSION {3,4,5}",
        INTM,
        [lambda: _region(INTM, M.RANGE, 3, 5), lambda: _region(INTM, M.SET_EXCLUSION, [3, 4, 5])],
        EMPTY,
    ),
    (
        "INT RANGE [3,5] + SET_EXCLUSION {3,5}",
        INTM,
        [lambda: _region(INTM, M.RANGE, 3, 5), lambda: _region(INTM, M.SET_EXCLUSION, [3, 5])],
        NONEMPTY,
    ),
    (
        "INT RANGE [3,5] + EXACT 4 + NOT_EQUAL 4",
        INTM,
        [lambda: _region(INTM, M.RANGE, 3, 5), lambda: _region(INTM, M.EXACT, 4), lambda: _region(INTM, M.NOT_EQUAL, 4)],
        EMPTY,
    ),
    # truthy conditions
    (
        "TRUTHY yes + TRUTHY no",
        TRUTHY,
        [lambda: _region(TRUTHY, M.TRUTHY, "yes"), lambda: _region(TRUTHY, M.TRUTHY, "no")],
        EMPTY,
    ),
    (
        "TRUTHY yes + TRUTHY ok",
        TRUTHY,
        [lambda: _region(TRUTHY, M.TRUTHY, "yes"), lambda: _region(TRUTHY, M.TRUTHY, "ok")],
        NONEMPTY,
    ),
    ("TRUTHY yes + EXACT no", TRUTHY, [lambda: _region(TRUTHY, M.TRUTHY, "yes"), lambda: _region(TRUTHY, M.EXACT, "no")], EMPTY),
    ("TRUTHY yes + PREFIX y", TRUTHY, [lambda: _region(TRUTHY, M.TRUTHY, "yes"), lambda: _region(TRUTHY, M.PREFIX, "y")], NONEMPTY),
    ("TRUTHY yes + PREFIX n", TRUTHY, [lambda: _region(TRUTHY, M.TRUTHY, "yes"), lambda: _region(TRUTHY, M.PREFIX, "n")], EMPTY),
    ("TRUTHY yes + IS_NOT_NULL", TRUTHY, [lambda: _region(TRUTHY, M.TRUTHY, "yes"), lambda: _region(TRUTHY, M.PRESENCE, "IS_NOT_NULL")], NONEMPTY),
    ("TRUTHY yes + IS_NULL (null is unmapped)", TRUTHY, [lambda: _region(TRUTHY, M.TRUTHY, "yes"), lambda: _region(TRUTHY, M.PRESENCE, "IS_NULL")], EMPTY),
    # DECIMAL at the declared scale
    (
        "DECIMAL RANGE [1.00,2.00] + EXACT 3.00",
        DEC_E,
        [lambda: _region(DEC_E, M.RANGE, D("1.00"), D("2.00")), lambda: _region(DEC_E, M.EXACT, D("3.00"))],
        EMPTY,
    ),
    (
        "DECIMAL RANGE [1.00,2.00] + RANGE [2.01,3.00]",
        DEC_E,
        [lambda: _region(DEC_E, M.RANGE, D("1.00"), D("2.00")), lambda: _region(DEC_E, M.RANGE, D("2.01"), D("3.00"))],
        EMPTY,
    ),
    (
        "DECIMAL RANGE [1.00,2.00] + RANGE [2.00,3.00]",
        DEC_E,
        [lambda: _region(DEC_E, M.RANGE, D("1.00"), D("2.00")), lambda: _region(DEC_E, M.RANGE, D("2.00"), D("3.00"))],
        NONEMPTY,
    ),
    (
        "DECIMAL RANGE [1.00,2.00] + NOT_EQUAL 1.00",
        DEC_E,
        [lambda: _region(DEC_E, M.RANGE, D("1.00"), D("2.00")), lambda: _region(DEC_E, M.NOT_EQUAL, D("1.00"))],
        NONEMPTY,
    ),
    (
        "DECIMAL RANGE [1.00,1.02] + SET_EXCLUSION {1.00,1.01,1.02}",
        DEC_E,
        [
            lambda: _region(DEC_E, M.RANGE, D("1.00"), D("1.02")),
            lambda: _region(DEC_E, M.SET_EXCLUSION, [D("1.00"), D("1.01"), D("1.02")]),
        ],
        EMPTY,
    ),
    (
        "DECIMAL RANGE [1.00,1.02] + SET_EXCLUSION {1.00,1.02}",
        DEC_E,
        [
            lambda: _region(DEC_E, M.RANGE, D("1.00"), D("1.02")),
            lambda: _region(DEC_E, M.SET_EXCLUSION, [D("1.00"), D("1.02")]),
        ],
        NONEMPTY,
    ),
    (
        "DECIMAL RANGE [1.00,1.00] + NOT_EQUAL 1.00",
        DEC_E,
        [lambda: _region(DEC_E, M.RANGE, D("1.00"), D("1.00")), lambda: _region(DEC_E, M.NOT_EQUAL, D("1.00"))],
        EMPTY,
    ),
    # DATETIME roles: the engine keeps the sub-unit authored value, the table floors it
    (
        "DATETIME(s) EXACT 12:00:00.500 [engine: kept] + EXACT 12:00:00",
        WHEN,
        [lambda: _region(WHEN, M.EXACT, SUB, role="engine"), lambda: _region(WHEN, M.EXACT, T0, role="engine")],
        EMPTY,
    ),
    (
        "DATETIME(s) EXACT 12:00:00.500 [table: floored] + EXACT 12:00:00",
        WHEN,
        [lambda: _region(WHEN, M.EXACT, SUB, role="table"), lambda: _region(WHEN, M.EXACT, T0, role="table")],
        NONEMPTY,
    ),
]


@pytest.mark.parametrize(("label", "field", "builders", "expected"), CASES, ids=[case[0] for case in CASES])
def test_intersection_verdict(label, field, builders, expected):
    assert _verdict(field, *(build() for build in builders)) is expected
