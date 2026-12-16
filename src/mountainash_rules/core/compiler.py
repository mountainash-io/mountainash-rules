"""Typed authoring normalization and state-only dimension expressions."""

from __future__ import annotations

import typing as t

import mountainash.expressions as ma
from mountainash import MountainashDtype
from mountainash.core.dtypes import dtype_family
from mountainash.expressions import BaseExpressionAPI

from mountainash_rules.core.dimension import Dimension, DimensionsMetadata
from mountainash_rules.core.strategies import context_ref, strategy_for


def rule_flag_state(
    rel: t.Any, field: str | None, marker: BaseExpressionAPI
) -> tuple[BaseExpressionAPI, BaseExpressionAPI]:
    """Mapped flags are authoritative only when their authoring is consistent."""
    if field is None:
        return marker, ma.lit(False)
    if field not in rel.columns or dtype_family(rel.schema[field]) is not MountainashDtype.BOOL:
        raise ValueError(f"Rule flag {field!r} must be an existing Boolean column")
    flag = ma.col(field)
    return flag.fill_null(False), flag.is_null() | ((~flag).fill_null(False) & marker)  # type: ignore[operator]  # Mountainash #455


def rule_binding_expressions(
    rel: t.Any,
    dimensions: t.Sequence[Dimension],
) -> list[BaseExpressionAPI]:
    """Native payload and wildcard-state bindings of every rule operand; no admission.

    Each strategy definition binds its own operands (a PRESENCE operand is the authored
    ``IS_NULL``/``IS_NOT_NULL`` text whatever the observed field's datatype, so it binds as text).
    """
    schema = rel.collect_schema(allow_execution=False)
    columns: list[BaseExpressionAPI] = []
    for dim in dimensions:
        columns.extend(strategy_for(dim.match_strategy).bind(dim, schema))
    return columns


def normalize_rule_relation(rel: t.Any, dimensions: t.Sequence[Dimension]) -> t.Any:
    """Bind the rule operands of ``dimensions``; the rules are scored as given, never admitted."""
    columns = rule_binding_expressions(rel, dimensions)
    return rel.with_columns(*columns) if columns else rel


class DimensionCompiler:
    """Compile normalized state/payload bindings, independent of authoring form."""

    def compile_dimensions(
        self, metadata: DimensionsMetadata
    ) -> dict[str, BaseExpressionAPI]:
        return {
            dim.dimension_name: self.compile_dimension(dim)
            for dim in metadata.dimensions
        }

    def compile_dimension(self, dim: Dimension) -> BaseExpressionAPI:
        definition = strategy_for(dim.match_strategy)
        return definition.score(dim, definition.operand(dim), context_ref(dim))
