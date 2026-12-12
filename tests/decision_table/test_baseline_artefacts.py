"""Artefacts built on this branch equal those built by develop 48187a2.

Regenerate ``baseline_digests.json`` ONLY for an intentional change of entries, entry_sources,
pattern_conditions, entry metadata, entry columns or match rows:
``python tests/decision_table/baseline_artefacts.py --digests tests/decision_table/baseline_digests.json``
(``warnings`` are deliberately not digested: Phase 3 adds warnings).
"""

import json
from pathlib import Path

import pytest

from tests.decision_table import baseline_artefacts as base

HERE = Path(__file__).parent
EXPECTED = json.loads((HERE / "baseline_digests.json").read_text())


@pytest.mark.parametrize("workload", sorted(base.WORKLOADS))
def test_artefacts_are_identical_to_develop(backend_name, workload):
    actual = base.digests_for(backend_name, workload)
    expected = {k: v for k, v in EXPECTED.items() if k.startswith(f"{backend_name}/{workload}/")}
    assert expected, "baseline has no digests for this workload"
    assert actual == expected


@pytest.mark.parametrize("workload", sorted(base.SAVED_WORKLOADS))
def test_tables_saved_by_develop_load_and_match_identically(workload):
    loaded = base.load_saved(HERE / "baseline_saved" / workload.replace(":", "_"))
    assert base.digest_of_load(loaded, workload) == base.saved_expectation(workload)
