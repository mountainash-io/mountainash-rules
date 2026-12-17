"""Plan 4 Task 5: the unscored selection, join placement, error translation and query-stage logging."""

from __future__ import annotations

import dataclasses
import logging

import duckdb
import mountainash.expressions as ma
import polars as pl
import pytest
from mountainash.relations import Relation, relation

from mountainash_rules.core.aggregate import Aggregate
from mountainash_rules.core.constants import DataType, MatchStrategy
from mountainash_rules.core.dimension import ContextField, Dimension, DimensionsMetadata
from mountainash_rules.decision_table.errors import DecisionTableError

from tests.decision_table.apply_support import build_once, context_model
from tests.decision_table.table_fixtures import built, fees_rates_pair

Region = context_model(region=str)
Code = context_model(code=str)
NATIVE_ERRORS = {"polars": pl.exceptions.PolarsError, "ibis-duckdb": duckdb.Error}
LOGGER = "mountainash_rules.decision_table.apply"


@pytest.fixture
def fees_rates(backend_name):
    return build_once(backend_name, fees_rates_pair)


def pattern_only_scopes_rules():
    """Scope s2's entries require no pattern, and the pattern is the table's only dimension."""
    field = ContextField(name="code", data_type=DataType.STR, wildcard="*")
    metadata = DimensionsMetadata(
        uuid_column="rule_id",
        scope_column="scope",
        fields=(field,),
        dimensions=(Dimension(dimension_name="pre", context_field="code", match_strategy=MatchStrategy.PREFIX),),
        outputs=tuple(
            Aggregate(scope=s, output_name="score", contribution_column="score", data_type=DataType.INT)
            for s in ("s1", "s2")
        ),
    )
    data = {"rule_id": ["P", "Q"], "scope": ["s1", "s2"], "pre": ["EU", "*"], "score": [1, 2]}
    return data, metadata


@pytest.fixture
def pattern_only_scopes(backend_name):
    """Scope s2's entries require no pattern, and the pattern is the table's only dimension."""
    return build_once(backend_name, pattern_only_scopes_rules)


def test_with_nothing_left_to_score_every_selected_entry_matches_at_specificity_zero(pattern_only_scopes):
    rows = pattern_only_scopes.match([Code(request_id="x", code="US-1")], ["s2"]).fetch().matches.to_dicts()

    assert [(row["request_id"], row["scope"], row["specificity"], row["score"]) for row in rows] == [
        ("x", "s2", 0, 2)
    ]


# ---------------------------------------------------------------------------
# Joins run on the entries' backend; the small context relation is copied to it
# ---------------------------------------------------------------------------


def record_joins(monkeypatch) -> list[Relation]:
    """Every join built while matching, to be explained after the fact."""
    joined: list[Relation] = []
    original = Relation.join

    def join(self, other, **kwargs):
        result = original(self, other, **kwargs)
        joined.append(result)
        return result

    monkeypatch.setattr(Relation, "join", join)
    return joined


def assert_contexts_move_to_the_entries(backend_name, joined) -> None:
    assert joined
    placements = [join.explain() for join in joined]
    transfers = [line for placement in placements for line in placement.splitlines() if line.startswith("transfer ")]
    # the entries are never pulled to the host
    assert not any(line.split(": ", 1)[1].startswith("ibis") and "-> polars" in line for line in transfers), placements
    if backend_name == "ibis-duckdb":  # the check bites: the context batch is what is transferred
        assert any(line.split(": ", 1)[1].startswith("polars") and "-> ibis-duckdb" in line for line in transfers), placements


def test_the_scored_join_runs_where_the_entries_live(backend_name, monkeypatch):
    _, table, _, _ = built(backend_name, "patterns")
    joined = record_joins(monkeypatch)

    table.match([Code(request_id=1, code="EU-22")]).fetch()

    assert_contexts_move_to_the_entries(backend_name, joined)


@pytest.mark.parametrize("scopes", [["s2"], []])
def test_the_unscored_join_runs_where_the_entries_live(backend_name, pattern_only_scopes, monkeypatch, scopes):
    joined = record_joins(monkeypatch)

    pattern_only_scopes.match([Code(request_id="x", code="US-1")], scopes).fetch()

    assert_contexts_move_to_the_entries(backend_name, joined)


# ---------------------------------------------------------------------------
# Error translation
# ---------------------------------------------------------------------------


def test_a_native_error_while_matching_is_raised_as_a_decision_table_error_chained_to_it(backend_name, fees_rates):
    """An output that cannot be computed fails natively when the match executes."""
    broken = dataclasses.replace(fees_rates, entries=fees_rates.entries.with_columns(ma.lit("abc").cast(int).alias("fee")))

    with pytest.raises(DecisionTableError, match="decision table matching failed") as raised:
        broken.match([Region(request_id=1, region="EU")]).fetch()

    assert isinstance(raised.value.__cause__, NATIVE_ERRORS[backend_name])


def test_a_failure_while_the_query_runs_is_wrapped_on_both_backends(backend_name):
    """An invalid pattern fails natively while the matching query executes."""
    _, table, _, _ = built(backend_name, "patterns")
    rows = table.pattern_conditions.to_dicts()
    for row in rows:
        if row["strategy"] == "regex":
            row["pattern"] = "("  # not a regular expression
    broken = dataclasses.replace(
        table, pattern_conditions=relation({column: [row[column] for row in rows] for column in rows[0]})
    )

    with pytest.raises(DecisionTableError) as raised:
        broken.match([Code(request_id=1, code="EU-22")]).fetch()

    assert raised.value.__cause__ is not None
    assert not isinstance(raised.value.__cause__, DecisionTableError)


class _FailingContext:
    """A context object whose ``request_id`` raises the Rules' own error when fetch reads it."""

    model_fields_set = frozenset({"region"})
    region = "EU"

    def __init__(self, error):
        self._error = error

    @property
    def request_id(self):
        raise self._error


def test_the_rules_own_errors_are_not_rewrapped(fees_rates):
    own = DecisionTableError("rules' own")

    with pytest.raises(DecisionTableError) as raised:
        fees_rates.match([_FailingContext(own)]).fetch()

    assert raised.value is own


# ---------------------------------------------------------------------------
# Query-stage logging
# ---------------------------------------------------------------------------


def test_execution_counts_are_logged_at_each_query_stage(backend_name, caplog):
    """The counts are a descriptive profile: what is logged is consistent, never a fixed number."""
    _, table, _, _ = built(backend_name, "patterns")

    with caplog.at_level(logging.INFO, logger=LOGGER):
        table.match([Code(request_id=1, code="EU-22")]).fetch()

    records = [r for r in caplog.records if r.name == LOGGER]
    assert records and all("executions" in r.getMessage() for r in records)
    assert sum(r.executions for r in records) == records[-1].executions_total
