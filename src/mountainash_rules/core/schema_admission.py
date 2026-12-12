"""The one shared answer to "does this relation schema dtype admit this rule column".

Prevalidation's schema pass and the strategy definitions' row checks both ask it, so a column is
admitted or refused the same way everywhere.  Admission reads declarations only: no relation is
executed and no value is inspected, so it is cheap enough for empty relations (values receive their
own row checks).
"""

from __future__ import annotations

import typing as t

from mountainash.core.dtypes import ListDtype, dtype_family

from mountainash_rules.core.dimension import ContextField
from mountainash_rules.core.type_families import type_family


def _is_null_dtype(dtype: t.Any) -> bool:
    return "null" in str(dtype_family(dtype)).lower()


def _admits_declared_null(dtype: t.Any, field: ContextField) -> bool:
    """A null-typed column holds only the wildcard when the field declares null as its wildcard."""
    return field.wildcard_declared and field.wildcard is None and _is_null_dtype(dtype)


def schema_admits_scalar(dtype: t.Any, field: ContextField) -> bool:
    """Whether a scalar rule column of ``dtype`` is admitted for ``field``."""
    if _admits_declared_null(dtype, field):
        return True
    return type_family(field.data_type).admits_rule_scalar(dtype, timezone=field.timezone)


def schema_admits_list(dtype: t.Any, field: ContextField) -> bool:
    """Whether ``dtype`` is a list-like column (a null-typed column only for a declared null wildcard).

    List descriptors differ among supported backends but expose a stable family name.
    """
    if _admits_declared_null(dtype, field):
        return True
    family = str(dtype_family(dtype)).lower()
    return "list" in family or "array" in family


def schema_admits_element(dtype: t.Any, field: ContextField) -> bool:
    """Whether ``dtype`` is a concrete list whose element type is admitted for ``field``."""
    if not isinstance(dtype, ListDtype):
        return False
    return type_family(field.data_type).admits_rule_element(dtype.element, field)
