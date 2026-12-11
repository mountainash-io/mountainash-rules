import typing as t

import pytest
from mountainash.relations import relation
from pydantic import create_model

from mountainash_rules.engines.filter.engine import ExpressionRulesEngine

from tests.decision_table.oracles.finite_completion import contexts_over
from tests.decision_table.table_fixtures import FIXTURES, built


def _model(metadata):
    return create_model("Ctx", request_id=(str, ...), **{f.name: (t.Any, None) for f in metadata.fields})


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_table_match_returns_the_sources_the_engine_selects_from_the_authored_rules(backend_name, name):
    validated, table, grid, _ = built(backend_name, name)
    metadata = validated.source_metadata
    engine = ExpressionRulesEngine(rules=validated.rules, dimension_metadata=metadata)
    model, uuid = _model(metadata), metadata.uuid_column
    sources: dict = {}
    for row in table.entry_sources.to_dicts():
        sources.setdefault((row["scope"], row["entry_sources_id"]), set()).add(row["source_uuid"])
    for context in contexts_over(grid):
        survivors: dict = {}
        for row in relation(engine.evaluate(context=context).survivors).to_dicts():
            survivors.setdefault(row[metadata.scope_column] if metadata.scope_column else "default", set()).add(row[uuid])
        rows = table.match([model(request_id="c", **context)]).fetch().matches.to_dicts()
        matched: dict = {}
        for row in rows:
            members = sources[(row["scope"], row["entry_sources_id"])]
            assert members <= survivors.get(row["scope"], set()), (name, context)  # every matched entry is sound
            matched.setdefault(row["scope"], set()).update(members)
        # the union of the matched entries' sources equals the engine's survivors per scope; several entries that tie on
        # specificity (e.g. mutually exclusive rules under an omitted context) are legitimate, so no single "top" entry is chosen
        assert matched == {scope: members for scope, members in survivors.items() if members}, (name, context)
