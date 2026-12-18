"""Build a DecisionTable from prevalidated rules.

``build_decision_table`` runs stages a-f once, in order, over ``ValidatedRules.rules`` (the
relation prevalidation already captured: nothing is validated or fetched again).  The stages
share a Mountainash materialization scope: relations read more than once are checkpointed
(``owner.checkpoint``), every terminal relation is snapshotted whatever the checkpoint policy
and detached so that it outlives the scope, and a failure at any point closes the scope and
with it every snapshot it owns.

Backend execution counts (scalar reads and snapshots the build issues) are logged at each stage boundary on this module's logger;
they are observability, not part of the result.
"""

from __future__ import annotations

import logging
import typing as t
import uuid
from dataclasses import dataclass

from mountainash import CheckpointPolicy, materialization_scope
from mountainash.relations import Relation

from mountainash_rules.decision_table.prevalidate import ValidatedRules
from mountainash_rules.decision_table.stages import (
    Materializer,
    stage_a_boundaries,
    stage_b_pieces,
    stage_c_coverage,
    stage_d_membership,
    stage_e_entry_sources,
    stage_f_entries,
)
from mountainash_rules.decision_table.table import DecisionTable

logger = logging.getLogger(__name__)


@dataclass
class _Executions:
    """Backend executions issued by the build, logged per stage."""

    total: int = 0
    reported: int = 0

    def boundary(self, stage: str) -> None:
        since, self.reported = self.total - self.reported, self.total
        logger.info(
            "decision table build stage %s: %d backend executions (%d in total)",
            stage,
            since,
            self.total,
            extra={"build_stage": stage, "executions": since, "executions_total": self.total},
        )


class _ScopeMaterializer(Materializer):
    """Stage hooks backed by a materialization scope; counts what executes."""

    def __init__(self, owner: t.Any, executions: _Executions):
        self._owner = owner
        self._executions = executions

    def checkpoint(self, relation: Relation, *, replaces: Relation | None = None) -> Relation:
        result = self._owner.checkpoint(relation, replaces=replaces)
        if result is not relation:  # the policy copied this stage
            self._executions.total += 1
        return result

    def count_rows(self, relation: Relation) -> int:
        self._executions.total += 1
        return relation.count_rows()


def build_decision_table(
    validated: ValidatedRules,
    *,
    checkpoint: CheckpointPolicy = CheckpointPolicy.EVERY_STAGE,
) -> DecisionTable:
    """Build the DecisionTable of ``validated`` rules.

    ``checkpoint`` chooses which reusable intermediates are copied (``EVERY_STAGE`` or
    ``NEVER``, or ``CheckpointPolicy.every(k)``); the table is the same whichever is chosen.
    """
    executions = _Executions()
    with materialization_scope(checkpoint=checkpoint) as owner:
        reuse = _ScopeMaterializer(owner, executions)

        boundaries = stage_a_boundaries(validated, reuse)
        executions.boundary("a")
        pieces = stage_b_pieces(boundaries)
        executions.boundary("b")
        coverage = stage_c_coverage(boundaries, pieces)
        executions.boundary("c")
        membership = stage_d_membership(coverage, reuse)
        executions.boundary("d")
        folded = stage_e_entry_sources(validated, membership, reuse)
        executions.boundary("e")
        emitted = stage_f_entries(boundaries, membership, folded)

        # Every terminal relation is snapshotted whatever the checkpoint policy, then detached
        # so it outlives the scope; everything else the scope owns is released at its close.
        terminals = []
        for relation in (emitted.entries, emitted.entry_sources, emitted.pattern_conditions):
            terminals.append(owner.detach(owner.snapshot(relation)))
            executions.total += 1
        executions.boundary("f")
    entries, entry_sources, pattern_conditions = terminals
    build_id = uuid.uuid4().hex  # opaque id of this built table; not derived from the inputs
    return DecisionTable(
        entries=entries,
        source_metadata=validated.source_metadata,
        entry_sources=entry_sources,
        pattern_conditions=pattern_conditions,
        build_id=build_id,
    )
