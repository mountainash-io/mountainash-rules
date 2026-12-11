"""Artefact dump of 24 decision-table workloads, used to prove construction is unchanged.

Run unmodified on ``develop`` 48187a2 and on this branch; it imports only modules that exist on both.
Per workload and backend it records ``entries``, ``entry_sources``, ``pattern_conditions``,
``entry_metadata``, ``entries_columns``, ``matches`` (row-sorted) and, in the full dump only,
``warnings``.  ``digests()`` hashes the six artefacts (never ``warnings``).

CLI (run from the checkout whose ``src`` should be measured, with ``PYTHONPATH=.``):

    baseline_artefacts.py <out.json>              full JSON dump (incl. warnings)
    baseline_artefacts.py --digests <path>        SHA-256 digests per backend/workload/artefact
    baseline_artefacts.py --executions <path>     execution profile of the fixtures (report only, never asserted)
    baseline_artefacts.py --save <dir>            Parquet tables saved by this checkout (Polars)

Every workload must build: a workload that raises fails generation instead of being recorded.
DECIMAL probe workloads author only values at the declared scale.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys
import typing as t
from decimal import Decimal
from pathlib import Path

import mountainash as ma
import polars as pl
from pydantic import create_model

from mountainash_rules.core.aggregate import Aggregate
from mountainash_rules.core.constants import DataType, MatchStrategy as M
from mountainash_rules.core.dimension import ContextField, Dimension, DimensionsMetadata
from mountainash_rules.decision_table.build import build_decision_table
from mountainash_rules.decision_table.prevalidate import prevalidate
from mountainash_rules.decision_table.table import DecisionTable

from tests.decision_table.construction_support import rules_relation, validated_rules
from tests.decision_table.oracles.finite_completion import contexts_over
from tests.decision_table.table_fixtures import FIXTURES

HERE = Path(__file__).parent
BACKENDS = ("polars", "ibis-duckdb")
ARTEFACT_NAMES = ("entries", "entry_sources", "pattern_conditions", "entry_metadata", "entries_columns", "matches")
SAVED_WORKLOADS = ("fixture:patterns", "fixture:truthy", "probe:context_regex")

SCORE = Aggregate(scope="s", output_name="score", contribution_column="score", data_type=DataType.INT)
REGION = ContextField(name="region", data_type=DataType.STR, wildcard="*")
TAG = ContextField(name="tag", data_type=DataType.STR, wildcard=None, wildcard_declared=True)
NUM = ContextField(name="n", data_type=DataType.INT, wildcard=None, wildcard_declared=True)
NUM_MARKED = ContextField(name="n", data_type=DataType.INT, wildcard=-999)
CODE = ContextField(name="code", data_type=DataType.STR, wildcard="*")
DAY = ContextField(name="day", data_type=DataType.DATE, wildcard=None, wildcard_declared=True)
AMOUNT = ContextField(
    name="amount", data_type=DataType.DECIMAL, precision=16, scale=2, rounding="half_to_even", wildcard=Decimal("-999.99")
)
AMOUNT_AWAY = ContextField(
    name="amount", data_type=DataType.DECIMAL, precision=16, scale=2, rounding="half_away_from_zero",
    wildcard=None, wildcard_declared=True,
)
WHEN_S = ContextField(
    name="when", data_type=DataType.DATETIME, datetime_unit="s", timezone="naive", wildcard=None, wildcard_declared=True
)
UTC_MARKER = dt.datetime(1900, 1, 1, tzinfo=dt.timezone.utc)
WHEN_UTC = ContextField(
    name="when", data_type=DataType.DATETIME, datetime_unit="s", timezone="utc", wildcard=UTC_MARKER
)


def dim(name, strategy, field, **kw):
    return Dimension(dimension_name=name, context_field=field, match_strategy=strategy, **kw)


def meta(fields, *dims):
    return DimensionsMetadata(
        uuid_column="rule_id", scope_column="scope", fields=tuple(fields), dimensions=tuple(dims), outputs=(SCORE,)
    )


def rules(n, **cols):
    return {"rule_id": [f"R{i + 1}" for i in range(n)], "scope": ["s"] * n, **cols, "score": [1 << i for i in range(n)]}


def list_col(values, dtype):
    return pl.Series(values, dtype=pl.List(dtype))


# ---------------------------------------------------------------------------
# Probe workloads: each returns (data, metadata, contexts); an omitted context key is an unsupplied field
# ---------------------------------------------------------------------------


def set_membership():
    data = rules(5, regions=list_col([["EU", "US"], ["*"], [], ["APAC"], ["JP", "EU", "EU"]], pl.Utf8))
    md = meta([REGION], dim("regions", M.SET_MEMBERSHIP, "region"))
    ctx = [{"region": v} for v in ("EU", "US", "APAC", "JP", "*", "", None)] + [{}]
    return data, md, ctx


def set_membership_nullwild():
    data = rules(4, tags=list_col([["x", "y"], None, [], ["z"]], pl.Utf8))
    md = meta([TAG], dim("tags", M.SET_MEMBERSHIP, "tag"))
    ctx = [{"tag": v} for v in ("x", "y", "z", "w", None)] + [{}]
    return data, md, ctx


def set_membership_int():
    data = rules(3, ns=list_col([[1, 2], [-999], []], pl.Int64))
    md = meta([NUM_MARKED], dim("ns", M.SET_MEMBERSHIP, "n"))
    ctx = [{"n": v} for v in (1, 2, 3, -999, None)] + [{}]
    return data, md, ctx


def set_membership_date():
    D = dt.date
    data = rules(4, days=list_col([[D(2024, 1, 1), D(2024, 1, 2)], [], [D(2024, 1, 2), D(2024, 3, 1)], None], pl.Date))
    md = meta([DAY], dim("days", M.SET_MEMBERSHIP, "day"))
    ctx = [{"day": v} for v in (D(2024, 1, 1), D(2024, 1, 2), D(2024, 3, 1), D(2024, 6, 1), None)] + [{}]
    return data, md, ctx


def set_exclusion():
    data = rules(5, regions=list_col([["EU"], ["*"], [], ["US", "APAC"], ["EU", "US"]], pl.Utf8))
    md = meta([REGION], dim("regions", M.SET_EXCLUSION, "region"))
    ctx = [{"region": v} for v in ("EU", "US", "APAC", "JP", "*", "", None)] + [{}]
    return data, md, ctx


def set_exclusion_nullwild():
    data = rules(4, tags=list_col([["x"], None, [], ["y", "z"]], pl.Utf8))
    md = meta([TAG], dim("tags", M.SET_EXCLUSION, "tag"))
    ctx = [{"tag": v} for v in ("x", "y", "z", "w", None)] + [{}]
    return data, md, ctx


def sets_conjoined():
    """Membership and exclusion on one field plus an EXACT: positive grouping with a negation column."""
    data = rules(
        4,
        inc=list_col([["EU", "US"], ["*"], ["EU"], ["US"]], pl.Utf8),
        exc=list_col([["US"], ["EU"], ["*"], []], pl.Utf8),
        one=["*", "EU", "*", "US"],
    )
    md = meta(
        [REGION],
        dim("inc", M.SET_MEMBERSHIP, "region"),
        dim("exc", M.SET_EXCLUSION, "region"),
        dim("one", M.EXACT, "region"),
    )
    ctx = [{"region": v} for v in ("EU", "US", "APAC", "*", None)] + [{}]
    return data, md, ctx


def not_equal():
    data = rules(4, ne=["EU", "*", "US", "APAC"])
    md = meta([REGION], dim("ne", M.NOT_EQUAL, "region"))
    ctx = [{"region": v} for v in ("EU", "US", "APAC", "*", None)] + [{}]
    return data, md, ctx


def not_equal_int_nullwild():
    data = rules(3, ne=pl.Series([5, None, 7], dtype=pl.Int64))
    md = meta([NUM], dim("ne", M.NOT_EQUAL, "n"))
    ctx = [{"n": v} for v in (4, 5, 6, 7, None)] + [{}]
    return data, md, ctx


def context_regex():
    data = rules(3, region=["EU", "US", "*"])
    md = meta(
        [REGION, CODE],
        dim("region", M.EXACT, "region"),
        dim("upper", M.CONTEXT_REGEX, "code", regex_pattern="^[A-Z]"),
    )
    ctx = [{"region": r, "code": c} for r in ("EU", "US") for c in ("EU-1", "us-2", "", None)]
    return data, md, ctx + [{"region": "EU"}, {"code": "AB"}]


def context_regex_plain():
    """A pattern in the subset whose meaning is identical in every backend flavour."""
    data = rules(3, region=["EU", "US", "*"])
    md = meta(
        [REGION, CODE],
        dim("region", M.EXACT, "region"),
        dim("eu", M.CONTEXT_REGEX, "code", regex_pattern="^EU"),
    )
    ctx = [{"region": r, "code": c} for r in ("EU", "US") for c in ("EU-1", "us-2", "EU", None)]
    return data, md, ctx + [{"region": "EU"}, {"code": "EUX"}]


def decimal_range():
    """Authored endpoints at the declared scale (2); sub-scale values appear only as contexts."""
    D = Decimal
    data = rules(
        5,
        lo=pl.Series([D("1.00"), D("-999.99"), D("1.01"), D("2.00"), D("-999.99")], dtype=pl.Decimal(16, 2)),
        hi=pl.Series([D("2.00"), D("2.00"), D("1.99"), D("-999.99"), D("-999.99")], dtype=pl.Decimal(16, 2)),
    )
    md = meta([AMOUNT], dim("amt", M.RANGE, "amount", range_min_field="lo", range_max_field="hi"))
    amounts = ("0.99", "1.00", "1.004", "1.005", "1.01", "1.99", "2.00", "2.004", "2.005", "2.01", "-999.99")
    ctx = [{"amount": D(v)} for v in amounts] + [{"amount": None}, {}]
    return data, md, ctx


def decimal_range_away():
    D = Decimal
    data = rules(
        3,
        lo=pl.Series([D("1.01"), None, D("2.01")], dtype=pl.Decimal(16, 2)),
        hi=pl.Series([D("2.01"), D("1.01"), None], dtype=pl.Decimal(16, 2)),
    )
    md = meta([AMOUNT_AWAY], dim("amt", M.RANGE, "amount", range_min_field="lo", range_max_field="hi"))
    amounts = ("1.00", "1.004", "1.005", "1.01", "2.00", "2.004", "2.005", "2.01")
    ctx = [{"amount": D(v)} for v in amounts] + [{"amount": None}, {}]
    return data, md, ctx


def datetime_exact():
    T = dt.datetime
    base = T(2024, 1, 1, 12, 0, 0)
    half = base.replace(microsecond=500000)
    data = rules(
        4, w=pl.Series([base, half, base + dt.timedelta(seconds=1), None], dtype=pl.Datetime("us"))
    )
    md = meta([WHEN_S], dim("w", M.EXACT, "when"))
    values = (base, half, base + dt.timedelta(seconds=1), base.replace(microsecond=999999), base - dt.timedelta(seconds=1), None)
    return data, md, [{"when": v} for v in values] + [{}]


def datetime_utc_exact():
    """UTC DATETIME with unit ``s``: aware authored values, an aware marker, one sub-unit authored value."""
    T, utc = dt.datetime, dt.timezone.utc
    base = T(2024, 1, 1, 12, 0, 0, tzinfo=utc)
    half = base.replace(microsecond=500000)
    data = rules(
        5,
        w=pl.Series(
            [base, half, base + dt.timedelta(seconds=1), UTC_MARKER, base + dt.timedelta(seconds=2)],
            dtype=pl.Datetime("us", "UTC"),
        ),
    )
    md = meta([WHEN_UTC], dim("w", M.EXACT, "when"))
    values = (
        base, half, base + dt.timedelta(seconds=1), base.replace(microsecond=999999),
        base - dt.timedelta(seconds=1), UTC_MARKER, None,
    )
    return data, md, [{"when": v} for v in values] + [{}]


PROBES = {
    fn.__name__: fn
    for fn in (
        set_membership, set_membership_nullwild, set_membership_int, set_membership_date,
        set_exclusion, set_exclusion_nullwild, sets_conjoined, not_equal, not_equal_int_nullwild,
        context_regex, context_regex_plain, decimal_range, decimal_range_away,
        datetime_exact, datetime_utc_exact,
    )
}
FIXTURE_NAMES = tuple(FIXTURES)


def _fixture_workload(fixture):
    def workload():
        data, metadata, grid, _ = fixture()
        return data, metadata, contexts_over(grid)

    return workload


WORKLOADS: dict[str, t.Callable[[], tuple]] = {
    **{f"fixture:{name}": _fixture_workload(fn) for name, fn in FIXTURES.items()},
    **{f"probe:{name}": fn for name, fn in PROBES.items()},
}


# ---------------------------------------------------------------------------
# Dump, digests, profile, saved tables
# ---------------------------------------------------------------------------


def _rows(rel):
    return sorted(rel.to_dicts(), key=lambda d: json.dumps(d, default=str, sort_keys=True))


def _requests(metadata, contexts):
    model = create_model("Ctx", request_id=(str, ...), **{f.name: (t.Any, None) for f in metadata.fields})
    return [model(request_id=f"c{i}", **c) for i, c in enumerate(contexts)]


def _match_rows(table, metadata, contexts):
    return _rows(table.match(_requests(metadata, contexts)).fetch().matches)


def dump_workload(backend: str, name: str) -> dict:
    """Artefacts (and warnings) of one workload; raises if the workload does not build."""
    data, metadata, contexts = WORKLOADS[name]()
    validated = validated_rules(backend, data, metadata)
    table = build_decision_table(validated)
    return {
        "warnings": [[f.kind, f.severity, f.detail, [str(u) for u in f.rule_uuids]] for f in validated.warnings],
        "entries": _rows(table.entries),
        "entry_sources": _rows(table.entry_sources),
        "pattern_conditions": _rows(table.pattern_conditions),
        "entry_metadata": table.entry_metadata.model_dump(mode="json"),
        "entries_columns": list(table.entries.columns),
        "matches": _match_rows(table, metadata, contexts),
    }


def dump() -> dict:
    return {f"{backend}/{name}": dump_workload(backend, name) for backend in BACKENDS for name in WORKLOADS}


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def digests_for(backend: str, name: str) -> dict[str, str]:
    record = dump_workload(backend, name)
    return {f"{backend}/{name}/{artefact}": _digest(record[artefact]) for artefact in ARTEFACT_NAMES}


def digests() -> dict[str, str]:
    return {key: value for backend in BACKENDS for name in WORKLOADS for key, value in digests_for(backend, name).items()}


def execution_profile(backend: str, name: str) -> dict[str, int]:
    """Per-kind execution counts observed around ``prevalidate`` of a fixture (descriptive only, never asserted)."""
    data, metadata, _ = WORKLOADS[name if ":" in name else f"fixture:{name}"]()
    rel = rules_relation(backend, data)
    with ma.observe_executions() as obs:
        prevalidate(rel, metadata)
    return {str(kind): int(count) for kind, count in sorted(obs.counts.items(), key=lambda kv: str(kv[0]))}


def save_tables(outdir) -> None:
    """Build the saved-table workloads on Polars and save each under ``outdir/<workload with ':' as '_'>``."""
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    for name in SAVED_WORKLOADS:
        data, metadata, _ = WORKLOADS[name]()
        table = build_decision_table(validated_rules("polars", data, metadata))
        table.save(str(outdir / name.replace(":", "_")))


def load_saved(path) -> DecisionTable:
    return DecisionTable.load(str(path))


def digest_of_load(table: DecisionTable, name: str) -> dict[str, str]:
    """Digests of a loaded table's entry metadata and its match rows over the workload's contexts."""
    _, metadata, contexts = WORKLOADS[name]()
    return {
        "entry_metadata": _digest(table.entry_metadata.model_dump(mode="json")),
        "matches": _digest(_match_rows(table, metadata, contexts)),
    }


def saved_expectation(name: str) -> dict[str, str]:
    expected = json.loads((HERE / "baseline_digests.json").read_text())
    return {artefact: expected[f"polars/{name}/{artefact}"] for artefact in ("entry_metadata", "matches")}


def _write_json(path, value, **kwargs) -> None:
    Path(path).write_text(json.dumps(value, default=str, sort_keys=True, **kwargs))


def main(argv: list[str]) -> None:
    if len(argv) == 2 and argv[0] == "--digests":
        _write_json(argv[1], digests(), indent=0)
    elif len(argv) == 2 and argv[0] == "--executions":
        profile = {f"{b}/fixture:{n}": execution_profile(b, n) for b in BACKENDS for n in FIXTURE_NAMES}
        _write_json(argv[1], profile, indent=0)
    elif len(argv) == 2 and argv[0] == "--save":
        save_tables(argv[1])
    elif len(argv) == 1 and not argv[0].startswith("--"):
        _write_json(argv[0], dump(), indent=0)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
