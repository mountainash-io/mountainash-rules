"""Rules whose conditions on one context field cannot all hold, from the shared lowered cells.

Each dimension is lowered by its strategy definition (``column_plan``) and interpreted by its
field family exactly as construction does; the family decides emptiness from those regions.
"""

from __future__ import annotations

import typing as t

import mountainash.expressions as ma
from mountainash.relations import Relation

from mountainash_rules.core import lowering as low
from mountainash_rules.core.dimension import Dimension
from mountainash_rules.core.errors import StrategyError
from mountainash_rules.core.strategies import strategy_for
from mountainash_rules.decision_table.errors import DecisionTableError
from mountainash_rules.decision_table.fields import (
    BOUND_SCOPE,
    BOUND_UUID,
    SCOPE,
    SOURCE_UUID,
    Field,
    concrete_flag,
    family_for,
    required_outcome,
)


def unsatisfiable_rules(
    bound: Relation, dimensions: t.Sequence[Dimension]
) -> list[tuple[str, str, Relation]]:
    """``(context field, reason, rules)`` for rules whose conditions on a field cannot all hold.

    Each dimension is lowered and interpreted exactly as construction does; the field family's
    ``unsatisfiable_rules`` decides emptiness from those regions.  A rule requiring a null
    context value (a presence test) together with any other concrete condition on the
    same field is unsatisfiable across families.
    """
    schema = bound.collect_schema(allow_execution=False)
    by_field: dict[str, list[tuple[int, Dimension, low.Region]]] = {}
    families: dict[str, dict[type, Field]] = {}
    for index, dimension in enumerate(dimensions):
        definition = strategy_for(dimension.match_strategy)
        if not definition.operand_columns(dimension):
            continue  # the pattern is metadata, not a rule column
        try:
            lowered = definition.column_plan(dimension, schema).lowered
        except StrategyError as exc:
            raise DecisionTableError(str(exc)) from exc
        family = family_for(dimension)
        by_field.setdefault(dimension.context_field, []).append((index, dimension, family.interpret(lowered)))
        families.setdefault(dimension.context_field, {})[type(family)] = family

    found: list[tuple[str, str, Relation]] = []
    for field_name, entries in by_field.items():
        for family_type, family in families[field_name].items():
            members = [entry for entry in entries if type(family_for(entry[1])) is family_type]
            found.append((field_name, "conflicting conditions", family.unsatisfiable_rules(bound, members)))
        presence = [e for e in entries if strategy_for(e[1].match_strategy).tests_nullness]
        concrete = [e for e in entries if not strategy_for(e[1].match_strategy).tests_nullness]
        if presence and concrete:
            null = ma.lit(False)
            for _, _, region in presence:
                null = null | required_outcome(region).eq(1)
            other = ma.lit(False)
            for _, _, region in concrete:
                other = other | concrete_flag(region)
            keys = bound.filter((null & other).fill_null(False)).select(
                ma.col(BOUND_SCOPE).alias(SCOPE), ma.col(BOUND_UUID).alias(SOURCE_UUID)
            )
            found.append((field_name, "both null and concrete", keys))
    return found
