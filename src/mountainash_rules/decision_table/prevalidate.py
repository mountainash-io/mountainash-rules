"""Capture and validate authored DecisionTable rules before construction.

``prevalidate`` snapshots the rules once, runs the schema pass (``prevalidate_schema``: metadata and
schema only, no execution) and then the check catalogue (``prevalidate_checks``: one Mountainash
``ValidationRunner`` run), and aggregates every breach.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mountainash_rules.core.dimension import DimensionsMetadata
from mountainash_rules.decision_table.findings import Finding
from mountainash_rules.decision_table.prevalidate_checks import build_catalogue, run_catalogue, suppress
from mountainash_rules.decision_table.prevalidate_schema import run_schema_pass


class DataContractError(ValueError):
    """All blocking rule-data breaches and concurrently discovered warnings."""

    def __init__(self, breaches: tuple[Finding, ...], warnings: tuple[Finding, ...]):
        self.breaches = breaches
        self.warnings = warnings
        super().__init__(f"{len(breaches)} decision-table data-contract breach(es)")


@dataclass(frozen=True)
class ValidatedRules:
    """The captured source relation and immutable validation result."""

    rules: Any
    source_metadata: DimensionsMetadata
    warnings: tuple[Finding, ...]


def _sorted_findings(findings: list[Finding]) -> tuple[Finding, ...]:
    return tuple(sorted(findings, key=lambda finding: (finding.kind, finding.detail, finding.rule_uuids)))


def prevalidate(rules: Any, metadata: DimensionsMetadata) -> ValidatedRules:
    """Capture ``rules`` once, aggregate all breaches, or return owned validation."""
    captured = rules.snapshot()
    copied_metadata = metadata.model_copy(deep=True)
    schema = captured.collect_schema(allow_execution=False)
    passed = run_schema_pass(copied_metadata, schema)
    catalogue = build_catalogue(copied_metadata, schema, passed.sound, passed.identified)
    uuid_column = copied_metadata.uuid_column if copied_metadata.uuid_column in schema else None
    findings = [*passed.findings, *suppress(run_catalogue(captured, catalogue, uuid_column))]
    breaches = _sorted_findings([finding for finding in findings if finding.severity == "error"])
    warnings = _sorted_findings([finding for finding in findings if finding.severity == "warning"])
    if breaches:
        raise DataContractError(breaches, warnings)
    return ValidatedRules(captured, copied_metadata, warnings)
