"""Conformance cases: authored rules and the contexts they are scored against."""

from __future__ import annotations

import typing as t
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import polars as pl

from mountainash_rules.core.constants import DataType, MatchStrategy
from mountainash_rules.core.dimension import ContextField, Dimension

MISSING = object()


@dataclass(frozen=True)
class Case:
    label: str
    strategy: MatchStrategy
    field: ContextField
    columns: tuple[str, ...]  # rule columns in operand order
    dtypes: tuple[t.Any, ...]  # polars dtypes of the rule columns (tests may use polars)
    rules: tuple[tuple, ...]  # authored cells per rule, one tuple per rule
    domain: tuple  # contexts: values, None (explicit null), MISSING, markers
    role: str = "engine"  # region role
    undecided_ok: bool = False  # contains() may answer None (non-plain regex)
    dim_kwargs: dict = dc_field(default_factory=dict)  # e.g. {"regex_pattern": "^EU"} for CONTEXT_REGEX

    def dimension(self) -> Dimension:
        base = {"dimension_name": "d", "context_field": self.field.name, "match_strategy": self.strategy}
        if self.strategy is MatchStrategy.RANGE:
            return Dimension(**base, range_min_field=self.columns[0], range_max_field=self.columns[1], **self.dim_kwargs)
        if self.strategy is MatchStrategy.CONTEXT_REGEX:
            return Dimension(**base, **self.dim_kwargs)
        return Dimension(**base, rule_field=self.columns[0], **self.dim_kwargs)

    def frame(self) -> pl.DataFrame:
        data = {column: [cells[i] for cells in self.rules] for i, column in enumerate(self.columns)}
        data["idx"] = list(range(len(self.rules)))
        return pl.DataFrame(data, schema={**dict(zip(self.columns, self.dtypes, strict=True)), "idx": pl.Int64})


STR = ContextField(name="region", data_type=DataType.STR, wildcard="*")
TAG = ContextField(name="tag", data_type=DataType.STR, wildcard=None, wildcard_declared=True)
CODE = ContextField(name="code", data_type=DataType.STR, wildcard="*")
INTM = ContextField(name="n", data_type=DataType.INT, wildcard=-999)
INTN = ContextField(name="n", data_type=DataType.INT, wildcard=None, wildcard_declared=True)
TRUTHY = ContextField(name="code", data_type=DataType.STR, wildcard="*", truthy={"yes": 1, "no": -1, "maybe": 0})
TRUTHY_NULL = ContextField(name="code", data_type=DataType.STR, wildcard="*", truthy={"yes": 1, "no": -1, None: 1})
OUTCOME_FIELD = ContextField(name="outcome__c", data_type=DataType.INT)
AMOUNT = ContextField(
    name="amount", data_type=DataType.DECIMAL, precision=16, scale=2, rounding="half_to_even", wildcard=D("-999.99")
)
AMOUNT_AWAY = ContextField(
    name="amount", data_type=DataType.DECIMAL, precision=16, scale=2, rounding="half_away_from_zero",
    wildcard=None, wildcard_declared=True,
)
DAY = ContextField(name="day", data_type=DataType.DATE, wildcard=date(1900, 1, 1))
WHEN_S = ContextField(name="when", data_type=DataType.DATETIME, datetime_unit="s", timezone="naive", wildcard=None, wildcard_declared=True)
WHEN_UTC = ContextField(
    name="when", data_type=DataType.DATETIME, datetime_unit="s", timezone="utc", wildcard=datetime(1900, 1, 1, tzinfo=UTC)
)
RATE = ContextField(name="rate", data_type=DataType.FLOAT, wildcard=-999.0)

DEC = pl.Decimal(16, 2)
UTC_US = pl.Datetime("us", "UTC")
TEXT_LIST = pl.List(pl.Utf8)

_BASE = datetime(2024, 1, 1, 12, 0, 0)
_BASE_UTC = _BASE.replace(tzinfo=UTC)
_DATETIME_CONTEXTS = (
    _BASE, _BASE.replace(microsecond=500000), _BASE.replace(microsecond=999999),
    _BASE + timedelta(seconds=1), _BASE - timedelta(seconds=1), None, MISSING,
)
_DATETIME_UTC_CONTEXTS = (
    _BASE_UTC, _BASE_UTC.replace(microsecond=500000), _BASE_UTC.replace(microsecond=999999),
    _BASE_UTC + timedelta(seconds=1), _BASE_UTC - timedelta(seconds=1), datetime(1900, 1, 1, tzinfo=UTC), None, MISSING,
)
_STR_CONTEXTS = ("EU", "US", "APAC", "JP", "*", "", None, MISSING)
_DEC_CONTEXTS = tuple(D(v) for v in ("0.99", "1.00", "1.01", "1.99", "2.00", "2.01", "3.00", "-999.99")) + (None, MISSING)

CASES: tuple[Case, ...] = (
    Case("exact-str", MatchStrategy.EXACT, STR, ("c",), (pl.Utf8,), (("EU",), ("*",)), ("EU", "US", "*", "", None, MISSING)),
    Case("exact-int-marker", MatchStrategy.EXACT, INTM, ("c",), (pl.Int64,), ((5,), (-999,)), (4, 5, 6, -999, None, MISSING)),
    Case("range-int-marker", MatchStrategy.RANGE, INTM, ("lo", "hi"), (pl.Int64, pl.Int64),
         ((3, 5), (-999, 5), (3, -999), (-999, -999)), (2, 3, 4, 5, 6, -999, None, MISSING)),
    Case("range-int-null-wildcard", MatchStrategy.RANGE, INTN, ("lo", "hi"), (pl.Int64, pl.Int64),
         ((3, 5), (None, 5), (3, None), (None, None)), (2, 3, 4, 5, 6, None, MISSING)),
    Case("min-int", MatchStrategy.MIN, INTM, ("c",), (pl.Int64,), ((3,), (-999,)), (2, 3, 4, -999, None, MISSING)),
    Case("max-int", MatchStrategy.MAX, INTM, ("c",), (pl.Int64,), ((3,), (-999,)), (2, 3, 4, -999, None, MISSING)),
    Case("presence", MatchStrategy.PRESENCE, STR, ("c",), (pl.Utf8,), (("IS_NULL",), ("IS_NOT_NULL",), ("*",)), ("EU", "*", None, MISSING)),
    Case("truthy", MatchStrategy.TRUTHY, TRUTHY, ("c",), (pl.Utf8,),
         (("yes",), ("no",), ("maybe",), ("*",)), ("yes", "no", "maybe", "other", "*", None, MISSING)),
    Case("truthy-null-mapped", MatchStrategy.TRUTHY, TRUTHY_NULL, ("c",), (pl.Utf8,),
         (("yes",), ("no",), ("*",)), ("yes", "no", "other", "*", None, MISSING)),
    Case("outcome", MatchStrategy.OUTCOME, OUTCOME_FIELD, ("c",), (pl.Int8,), ((1,), (-1,), (0,)), (-1, 0, 1, MISSING)),
    Case("prefix", MatchStrategy.PREFIX, STR, ("c",), (pl.Utf8,),
         (("EU-",), ("",), ("*",)), ("EU-1", "EU-", "EU", "US-1", "", "*", None, MISSING)),
    Case("suffix", MatchStrategy.SUFFIX, STR, ("c",), (pl.Utf8,),
         (("-1",), ("",), ("*",)), ("EU-1", "-1", "EU", "US-2", "", "*", None, MISSING)),
    Case("contains", MatchStrategy.CONTAINS, STR, ("c",), (pl.Utf8,),
         (("U-",), ("",), ("*",)), ("EU-1", "U-", "EU", "US-2", "", "*", None, MISSING)),
    Case("regex-plain", MatchStrategy.REGEX, STR, ("c",), (pl.Utf8,),
         (("^EU",), ("1$",), ("*",)), ("EU-1", "US-1", "EU", "", "*", None, MISSING)),
    Case("regex-class", MatchStrategy.REGEX, STR, ("c",), (pl.Utf8,),
         (("^[A-Z]+-\\d",), ("*",)), ("EU-1", "us-1", "", "*", None, MISSING), undecided_ok=True),
    Case("context-regex-class", MatchStrategy.CONTEXT_REGEX, CODE, (), (), ((), ()),
         ("EU-1", "us-2", "AB", "", "*", None, MISSING), undecided_ok=True, dim_kwargs={"regex_pattern": "^[A-Z]"}),
    Case("context-regex-plain", MatchStrategy.CONTEXT_REGEX, CODE, (), (), ((), ()),
         ("EU-1", "us-2", "EU", "AB", "", "*", None, MISSING), dim_kwargs={"regex_pattern": "^EU"}),
    Case("set-membership-str", MatchStrategy.SET_MEMBERSHIP, STR, ("c",), (TEXT_LIST,),
         ((["EU", "US"],), (["*"],), ([],), (["APAC"],), (["JP", "EU", "EU"],)), _STR_CONTEXTS),
    Case("set-membership-null-wildcard", MatchStrategy.SET_MEMBERSHIP, TAG, ("c",), (TEXT_LIST,),
         ((["x", "y"],), (None,), ([],), (["z"],)), ("x", "y", "z", "w", None, MISSING)),
    Case("set-exclusion-str", MatchStrategy.SET_EXCLUSION, STR, ("c",), (TEXT_LIST,),
         ((["EU"],), (["*"],), ([],), (["US", "APAC"],), (["EU", "US"],)), _STR_CONTEXTS),
    Case("set-exclusion-null-wildcard", MatchStrategy.SET_EXCLUSION, TAG, ("c",), (TEXT_LIST,),
         ((["x"],), (None,), ([],), (["y", "z"],)), ("x", "y", "z", "w", None, MISSING)),
    Case("set-membership-int", MatchStrategy.SET_MEMBERSHIP, INTM, ("c",), (pl.List(pl.Int64),),
         (([1, 2],), ([-999],), ([],), ([2, 3],)), (0, 1, 2, 3, -999, None, MISSING)),
    Case("not-equal-str", MatchStrategy.NOT_EQUAL, STR, ("c",), (pl.Utf8,),
         (("EU",), ("*",), ("US",), ("APAC",)), ("EU", "US", "APAC", "*", "", None, MISSING)),
    Case("not-equal-int-null-wildcard", MatchStrategy.NOT_EQUAL, INTN, ("c",), (pl.Int64,),
         ((5,), (None,), (7,)), (4, 5, 6, 7, None, MISSING)),
    Case("exact-date", MatchStrategy.EXACT, DAY, ("c",), (pl.Date,),
         ((date(2024, 1, 1),), (date(1900, 1, 1),)), (date(2023, 12, 31), date(2024, 1, 1), date(2024, 1, 2), date(1900, 1, 1), None, MISSING)),
    Case("range-date", MatchStrategy.RANGE, DAY, ("lo", "hi"), (pl.Date, pl.Date),
         ((date(2024, 1, 1), date(2024, 1, 31)), (date(1900, 1, 1), date(2024, 1, 31)), (date(2024, 1, 1), date(1900, 1, 1))),
         (date(2023, 12, 31), date(2024, 1, 1), date(2024, 1, 15), date(2024, 1, 31), date(2024, 2, 1), date(1900, 1, 1), None, MISSING)),
    Case("range-decimal-marker", MatchStrategy.RANGE, AMOUNT, ("lo", "hi"), (DEC, DEC),
         ((D("1.00"), D("2.00")), (D("-999.99"), D("2.00")), (D("1.00"), D("-999.99")), (D("2.00"), D("1.00")), (D("-999.99"), D("-999.99"))),
         _DEC_CONTEXTS),
    Case("range-decimal-null-endpoints", MatchStrategy.RANGE, AMOUNT_AWAY, ("lo", "hi"), (DEC, DEC),
         ((D("1.01"), D("2.01")), (None, D("1.01")), (D("2.01"), None)),
         tuple(D(v) for v in ("1.00", "1.01", "1.99", "2.00", "2.01", "2.02")) + (None, MISSING)),
    Case("set-exclusion-decimal", MatchStrategy.SET_EXCLUSION, AMOUNT, ("c",), (pl.List(DEC),),
         (([D("1.00"), D("2.00")],), ([D("-999.99")],), ([],)), _DEC_CONTEXTS),
    Case("exact-datetime", MatchStrategy.EXACT, WHEN_S, ("c",), (pl.Datetime("us"),),
         ((_BASE,), (_BASE.replace(microsecond=500000),), (_BASE + timedelta(seconds=1),), (None,)), _DATETIME_CONTEXTS),
    Case("exact-datetime-utc", MatchStrategy.EXACT, WHEN_UTC, ("c",), (UTC_US,),
         ((_BASE_UTC,), (_BASE_UTC.replace(microsecond=500000),), (_BASE_UTC + timedelta(seconds=1),), (datetime(1900, 1, 1, tzinfo=UTC),)),
         _DATETIME_UTC_CONTEXTS),
    Case("set-membership-datetime-utc", MatchStrategy.SET_MEMBERSHIP, WHEN_UTC, ("c",), (pl.List(UTC_US),),
         (([_BASE_UTC, _BASE_UTC + timedelta(seconds=1)],), ([_BASE_UTC.replace(microsecond=500000)],), ([],)),
         _DATETIME_UTC_CONTEXTS),
    Case("exact-float", MatchStrategy.EXACT, RATE, ("c",), (pl.Float64,),
         ((1.5,), (2.5,), (-999.0,)), (1.5, 2.5, 3.5, -999.0, None, MISSING)),
    # table-role variants: judged against the built table (the engine keeps a sub-unit authored DATETIME value, construction floors it)
    Case("exact-datetime-table", MatchStrategy.EXACT, WHEN_S, ("c",), (pl.Datetime("us"),),
         ((_BASE,), (_BASE.replace(microsecond=500000),), (_BASE + timedelta(seconds=1),)), _DATETIME_CONTEXTS, role="table"),
    Case("range-decimal-marker-table", MatchStrategy.RANGE, AMOUNT, ("lo", "hi"), (DEC, DEC),
         ((D("1.00"), D("2.00")), (D("-999.99"), D("2.00")), (D("1.00"), D("-999.99"))), _DEC_CONTEXTS, role="table"),
    Case("set-exclusion-decimal-table", MatchStrategy.SET_EXCLUSION, AMOUNT, ("c",), (pl.List(DEC),),
         (([D("1.00"), D("2.00")],), ([],)), _DEC_CONTEXTS, role="table"),
)
