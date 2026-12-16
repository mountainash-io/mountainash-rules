"""The shared schema-admission helper: one answer to "does this dtype admit this rule column"."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import polars as pl
import pytest
from mountainash.relations import relation

from mountainash_rules.core.constants import DataType
from mountainash_rules.core.dimension import ContextField
from mountainash_rules.core.schema_admission import schema_admits_element, schema_admits_list, schema_admits_scalar

from tests.decision_table.construction_support import rules_relation

DECIMAL = ContextField(
    name="amount", data_type=DataType.DECIMAL, precision=8, scale=2, rounding="half_to_even", wildcard=Decimal("-99.99")
)
STR = ContextField(name="region", data_type=DataType.STR, wildcard="*")
STR_NULL = ContextField(name="region", data_type=DataType.STR, wildcard=None, wildcard_declared=True)
DATETIME_NAIVE = ContextField(name="when", data_type=DataType.DATETIME, datetime_unit="us", timezone="naive")
DATETIME_UTC = ContextField(name="when", data_type=DataType.DATETIME, datetime_unit="us", timezone="utc")


def _dtype(backend_name: str, series: pl.Series):
    return rules_relation(backend_name, pl.DataFrame({"c": series})).collect_schema(allow_execution=False)["c"]


@pytest.mark.parametrize(
    ("series", "field", "admitted"),
    [
        (pl.Series([Decimal("1.00")], dtype=pl.Decimal(8, 2)), DECIMAL, True),
        (pl.Series([1]), DECIMAL, False),
        (pl.Series([1.5]), DECIMAL, False),
        (pl.Series(["1.00"]), DECIMAL, False),
        (pl.Series(["EU"]), STR, True),
        (pl.Series([1]), STR, False),
        (pl.Series([dt.datetime(2026, 1, 1)]), DATETIME_NAIVE, True),
        (pl.Series([dt.datetime(2026, 1, 1)]), DATETIME_UTC, False),
        (pl.Series([dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)]), DATETIME_UTC, True),
        (pl.Series([dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)]), DATETIME_NAIVE, False),
    ],
)
def test_scalar_admission(backend_name, series, field, admitted):
    assert schema_admits_scalar(_dtype(backend_name, series), field) is admitted


@pytest.mark.parametrize(
    ("series", "field", "admitted"),
    [
        (pl.Series([["EU"]]), STR, True),
        (pl.Series(["EU"]), STR, False),
    ],
)
def test_list_admission(backend_name, series, field, admitted):
    assert schema_admits_list(_dtype(backend_name, series), field) is admitted


@pytest.mark.parametrize(
    ("series", "field", "admitted"),
    [
        (pl.Series([["EU"]]), STR, True),
        (pl.Series([[1]]), STR, False),
        (pl.Series(["EU"]), STR, False),
        (pl.Series([[dt.datetime(2026, 1, 1)]]), DATETIME_NAIVE, True),
        (pl.Series([[dt.datetime(2026, 1, 1)]]), DATETIME_UTC, False),
        (pl.Series([[dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)]]), DATETIME_UTC, True),
    ],
)
def test_element_admission(backend_name, series, field, admitted):
    assert schema_admits_element(_dtype(backend_name, series), field) is admitted


@pytest.mark.parametrize(("field", "admitted"), [(STR_NULL, True), (STR, False)])
def test_null_typed_column_is_admitted_only_for_a_declared_null_wildcard(field, admitted):
    # DuckDB cannot hold a NULL-typed column, so this case is Polars-only.
    dtype = relation(pl.DataFrame({"c": pl.Series([None], dtype=pl.Null)})).collect_schema(allow_execution=False)["c"]
    assert schema_admits_scalar(dtype, field) is admitted
    assert schema_admits_list(dtype, field) is admitted
    assert schema_admits_element(dtype, field) is False
