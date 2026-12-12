"""``unsatisfiable_rule`` warnings come from the shared region intersection (complete satisfiability, D2)."""

import typing as t

import pytest
from pydantic import create_model

from mountainash_rules.core.aggregate import Aggregate
from mountainash_rules.core.constants import DataType, MatchStrategy as M
from mountainash_rules.core.dimension import ContextField, Dimension, DimensionsMetadata
from mountainash_rules.decision_table.build import build_decision_table
from mountainash_rules.decision_table.prevalidate import DataContractError, prevalidate

from tests.decision_table.construction_support import rules_relation, run_stages

REGION = ContextField(name="region", data_type=DataType.STR, wildcard="*")


def _metadata(*strategies, field=REGION):
    dims = tuple(
        Dimension(dimension_name=f"d{i}", context_field=field.name, match_strategy=s, rule_field=f"c{i}")
        for i, s in enumerate(strategies)
    )
    return DimensionsMetadata(uuid_column="rule_id", fields=(field,), dimensions=dims)


def _unsat(backend_name, data, metadata):
    validated = prevalidate(rules_relation(backend_name, data), metadata)
    return [f for f in validated.warnings if f.kind == "unsatisfiable_rule"]


def test_exact_with_a_disjoint_prefix_warns(backend_name):
    data = {"rule_id": ["bad", "ok"], "c0": ["EU-1", "EU-1"], "c1": ["US-", "EU-"]}
    found = _unsat(backend_name, data, _metadata(M.EXACT, M.PREFIX))
    assert [f.rule_uuids for f in found] == [("bad",)]
    assert found[0].detail == "'region': conflicting conditions"


def test_same_prefix_and_unknown_pairs_do_not_warn(backend_name):
    data = {"rule_id": ["r"], "c0": ["^[A-Z]"], "c1": ["EU"]}  # character class: Unknown
    assert _unsat(backend_name, data, _metadata(M.REGEX, M.EXACT)) == []


def test_exact_with_is_null_warns_but_wildcard_with_is_null_does_not(backend_name):
    data = {"rule_id": ["a", "b"], "c0": ["EU", "*"], "c1": ["IS_NULL", "IS_NULL"]}
    found = _unsat(backend_name, data, _metadata(M.EXACT, M.PRESENCE))
    assert [f.rule_uuids for f in found] == [("a",)]
    assert found[0].detail == "'region': both null and concrete"


def test_membership_with_exclusion_of_the_same_value_warns(backend_name):
    data = {"rule_id": ["bad", "ok"], "c0": [["EU"], ["EU"]], "c1": [["EU"], ["US"]]}
    found = _unsat(backend_name, data, _metadata(M.SET_MEMBERSHIP, M.SET_EXCLUSION))
    assert [f.rule_uuids for f in found] == [("bad",)]


def test_int_range_minus_exclusion_uses_successor_end_to_end(backend_name):
    field = ContextField(name="n", data_type=DataType.INT, wildcard=-999)
    dims = (
        Dimension(dimension_name="r", context_field="n", match_strategy=M.RANGE, range_min_field="lo", range_max_field="hi"),
        Dimension(dimension_name="x", context_field="n", match_strategy=M.SET_EXCLUSION, rule_field="ex"),
    )
    md = DimensionsMetadata(uuid_column="rule_id", fields=(field,), dimensions=dims)
    data = {"rule_id": ["bad", "ok"], "lo": [3, 3], "hi": [5, 5], "ex": [[3, 4, 5], [3, 5]]}
    assert [f.rule_uuids for f in _unsat(backend_name, data, md)] == [("bad",)]


def test_malformed_cell_rule_is_not_also_unsatisfiable(backend_name):
    data = {"rule_id": ["bad"], "c0": ["EU-1"], "c1": ["US-"], "c2": ["BOGUS"]}  # EXACT/PREFIX conflict plus invalid PRESENCE text
    with pytest.raises(DataContractError) as caught:
        prevalidate(rules_relation(backend_name, data), _metadata(M.EXACT, M.PREFIX, M.PRESENCE))
    assert [f.kind for f in caught.value.breaches] == ["invalid_presence_value"]
    assert all(w.kind != "unsatisfiable_rule" for w in caught.value.warnings)


def test_cross_column_contradiction_warns_but_construction_keeps_the_rule(backend_name):
    # EXACT `EU-1` and PREFIX `US-` sit in separate physical columns; stage c joins their coverage by source UUID,
    # so D8 (no pruning) requires the rule to stay covered and to match a context that leaves the field unknown.
    fee = Aggregate(output_name="fee", contribution_column="fee", data_type=DataType.INT)
    metadata = DimensionsMetadata(
        uuid_column="rule_id", fields=(REGION,), dimensions=_metadata(M.EXACT, M.PREFIX).dimensions, outputs=(fee,)
    )
    data = {"rule_id": ["bad", "ok"], "c0": ["EU-1", "EU-1"], "c1": ["US-", "EU-"], "fee": [1, 1]}
    validated = prevalidate(rules_relation(backend_name, data), metadata)
    assert [w.rule_uuids for w in validated.warnings if w.kind == "unsatisfiable_rule"] == [("bad",)]
    assert sorted(r["rule_id"] for r in validated.rules.to_dicts()) == ["bad", "ok"]  # construction receives every rule
    _, _, coverage = run_stages(validated)
    covered = {row["source_uuid"] for row in coverage.cell_coverage.to_dicts()}
    assert {"bad", "ok"} <= covered
    table = build_decision_table(validated)
    sources: dict = {}
    for row in table.entry_sources.to_dicts():
        sources.setdefault((row["scope"], row["entry_sources_id"]), set()).add(row["source_uuid"])
    model = create_model("Ctx", request_id=(str, ...), region=(t.Any, None))
    matches = table.match([model(request_id="omitted")]).fetch().matches.to_dicts()  # field omitted: unknown
    matched = set().union(*(sources[(row["scope"], row["entry_sources_id"])] for row in matches))
    assert "bad" in matched


def test_unsatisfiable_tuple_containing_a_null_still_warns(backend_name):
    n = ContextField(name="n", data_type=DataType.INT, wildcard=-999)
    region = ContextField(name="region", data_type=DataType.STR, wildcard=None, wildcard_declared=True)
    dims = (
        Dimension(dimension_name="r", context_field="n", match_strategy=M.RANGE, range_min_field="lo", range_max_field="hi"),
        Dimension(dimension_name="x", context_field="region", match_strategy=M.EXACT, rule_field="c"),
    )
    md = DimensionsMetadata(uuid_column="rule_id", fields=(n, region), dimensions=dims)
    data = {"rule_id": ["bad", "ok"], "lo": [7, 3], "hi": [3, 7], "c": [None, "EU"]}  # `bad` also carries the null wildcard
    assert [f.rule_uuids for f in _unsat(backend_name, data, md)] == [("bad",)]


def test_whole_list_null_wildcard_and_rules_sharing_a_tuple(backend_name):
    n = ContextField(name="n", data_type=DataType.INT, wildcard=-999)
    region = ContextField(name="region", data_type=DataType.STR, wildcard=None, wildcard_declared=True)
    dims = (
        Dimension(dimension_name="r", context_field="n", match_strategy=M.RANGE, range_min_field="lo", range_max_field="hi"),
        Dimension(dimension_name="s", context_field="region", match_strategy=M.SET_MEMBERSHIP, rule_field="s"),
    )
    md = DimensionsMetadata(uuid_column="rule_id", fields=(n, region), dimensions=dims)
    data = {"rule_id": ["bad1", "bad2", "ok"], "lo": [7, 7, 3], "hi": [3, 3, 7], "s": [None, None, ["EU"]]}
    assert [f.rule_uuids for f in _unsat(backend_name, data, md)] == [("bad1", "bad2")]  # same tuple, both reported


def test_null_against_not_null_is_a_conflict_not_a_null_and_concrete_rule(backend_name):
    data = {"rule_id": ["bad", "ok"], "c0": ["IS_NULL", "IS_NULL"], "c1": ["IS_NOT_NULL", "IS_NULL"]}
    found = _unsat(backend_name, data, _metadata(M.PRESENCE, M.PRESENCE))
    assert [(f.rule_uuids, f.detail) for f in found] == [(("bad",), "'region': conflicting conditions")]
