import typing as t

import polars as pl
import pytest
from mountainash.relations import relation
from pydantic import create_model

from mountainash_rules.core import regions as reg
from mountainash_rules.core.aggregate import Aggregate
from mountainash_rules.core.constants import DataType, MatchStrategy
from mountainash_rules.core.dimension import ContextField, DimensionsMetadata
from mountainash_rules.core.strategies import strategy_for
from mountainash_rules.core.type_families import type_family
from mountainash_rules.decision_table.build import build_decision_table
from mountainash_rules.engines.filter.engine import ExpressionRulesEngine

from tests.decision_table.construction_support import rules_relation, validated_rules
from tests.strategies.cases import CASES, MISSING, Case


def read_context(case: Case, value):
    """Contexts are generated at the declared scale (D11), so only a DATETIME context needs reading: it is truncated to its unit as the engine binds it."""
    if value is MISSING or value is None:
        return value
    return type_family(case.field.data_type).reduce(case.field, value)


def must_be_zero(case: Case, region, cells, value) -> bool:
    """The spec's zero rules: missing/null context without a declared mapping, the declared marker, an Everything region."""
    field = case.field
    if value is MISSING:
        return True
    if value is None:
        return not (field.truthy and None in field.truthy) and case.strategy.value != "presence"
    if field.wildcard_declared and value == field.wildcard:
        return case.strategy.value != "presence"
    if isinstance(region, reg.Everything):
        return True
    return STRATEGY_ZERO_RULES.get(case.strategy.value, lambda *_: False)(case, cells, value)


def _zero_range(case, cells, value):
    field = case.field
    marker = field.wildcard if field.wildcard_declared else object()
    lo, hi = cells
    scores = [
        0 if end == marker else (1 if (value >= end if side == "lo" else value <= end) else -1)
        for side, end in (("lo", lo), ("hi", hi))
    ]
    return min(scores) == 0  # a marker endpoint scores 0, so the minimum is 0 when it is the lower score


def _zero_truthy(case, cells, value):
    mapping = case.field.truthy
    return mapping.get(value, 0) == 0 or mapping.get(cells[0], 0) == 0


def _zero_outcome(case, cells, value):
    return cells[0] == 0 or value == 0


STRATEGY_ZERO_RULES = {"range": _zero_range, "truthy": _zero_truthy, "outcome": _zero_outcome}


def measure(case, backend_name, definition=None):
    """``(problems, non_zero_pairs)``: layer-invariant, zero-rule and undecided violations for one case."""
    dim = case.dimension()
    metadata = DimensionsMetadata(fields=(case.field,), dimensions=(dim,))
    definition = definition or strategy_for(case.strategy)
    engine = ExpressionRulesEngine(rules=rules_relation(backend_name, case.frame()), dimension_metadata=metadata)
    problems, nonzero = [], 0
    for value in case.domain:
        context = {} if value is MISSING else {case.field.name: value}
        explained = relation(engine.explain(context).frame).to_dicts()  # the explain frame is native to the backend: read it through `relation`
        scored = {row["idx"]: row[f"__t_{dim.dimension_name}"] for row in explained}
        for idx, cells in enumerate(case.rules):
            score = scored[idx]
            region = definition.region(metadata.dimensions[0], cells, case.role)
            if must_be_zero(case, region, cells, value):
                if score != 0:
                    problems.append(("expected-zero", cells, value, score))
                continue
            if score == 0:
                continue  # the invariant is silent where score is 0
            nonzero += 1
            inside = reg.contains(region, read_context(case, value))
            if inside is None:
                if not case.undecided_ok:
                    problems.append(("undecided", cells, value))
                continue
            if (score == 1) != inside:
                problems.append(("invariant", cells, value, score, inside))
    return problems, nonzero


ENGINE_CASES = [c for c in CASES if c.role == "engine"]
TABLE_CASES = [c for c in CASES if c.role == "table"]


@pytest.mark.parametrize("case", ENGINE_CASES, ids=lambda c: c.label)
def test_score_agrees_with_region_membership(backend_name, case):
    problems, nonzero = measure(case, backend_name)
    assert problems == [] and nonzero > 0


def measure_table(case, backend_name):
    """Table role: a rule is among the matched entries' sources exactly when the table-role region contains the context.

    The engine keeps a sub-unit authored DATETIME value that construction floors, so table-role cases are judged against the
    built table, never the engine (review A4). Marker, null and missing contexts are covered by the engine-side zero rules and
    by the baseline digests.
    """
    fee = Aggregate(output_name="fee", contribution_column="fee", data_type=DataType.INT)
    metadata = DimensionsMetadata(uuid_column="rule_id", fields=(case.field,), dimensions=(case.dimension(),), outputs=(fee,))
    frame = case.frame().with_columns(pl.col("idx").cast(pl.Utf8).alias("rule_id"), pl.lit(1).alias("fee"))
    table = build_decision_table(validated_rules(backend_name, frame, metadata))
    dim = metadata.dimensions[0]
    definition = strategy_for(case.strategy)
    model = create_model("Ctx", request_id=(str, ...), **{case.field.name: (t.Any, None)})
    sources: dict = {}
    for row in table.entry_sources.to_dicts():
        sources.setdefault((row["scope"], row["entry_sources_id"]), set()).add(row["source_uuid"])
    problems = []
    for value in case.domain:
        if value is MISSING or value is None or (case.field.wildcard_declared and value == case.field.wildcard):
            continue
        rows = table.match([model(request_id="c", **{case.field.name: value})]).fetch().matches.to_dicts()
        matched = set().union(*(sources[(row["scope"], row["entry_sources_id"])] for row in rows))
        for idx, cells in enumerate(case.rules):
            inside = reg.contains(definition.region(dim, cells, "table"), read_context(case, value))
            if inside is not None and (str(idx) in matched) != inside:
                problems.append((cells, value, str(idx) in matched, inside))
    return problems


@pytest.mark.parametrize("case", TABLE_CASES, ids=lambda c: c.label)
def test_table_role_regions_agree_with_the_built_table(backend_name, case):
    assert measure_table(case, backend_name) == []


def test_range_with_one_marker_endpoint_scores_zero_inside_and_minus_one_outside(backend_name):
    field = ContextField(name="n", data_type=DataType.INT, wildcard=-999)
    case = Case("range-marker-lo", MatchStrategy.RANGE, field, ("lo", "hi"), (pl.Int64, pl.Int64), ((-999, 5),), (4, 6))
    metadata = DimensionsMetadata(fields=(field,), dimensions=(case.dimension(),))
    engine = ExpressionRulesEngine(rules=rules_relation(backend_name, case.frame()), dimension_metadata=metadata)
    scores = {v: relation(engine.explain({"n": v}).frame).to_dicts()[0]["__t_d"] for v in (4, 6)}
    assert scores == {4: 0, 6: -1}


def test_a_wrong_region_is_caught(backend_name):
    case = next(c for c in CASES if c.strategy is MatchStrategy.EXACT and c.field.data_type is DataType.STR and c.role == "engine")

    class WrongRegion:
        def __init__(self, inner):
            self._inner = inner

        def region(self, dim, cells, role="engine"):
            return reg.ValueSet(frozenset({"zzz"}))

        def __getattr__(self, name):
            return getattr(self._inner, name)

    problems, _ = measure(case, backend_name, WrongRegion(strategy_for(case.strategy)))
    assert problems
