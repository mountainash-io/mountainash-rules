"""Membership regions over concrete field values plus explicit null.

The analysis domain is every supplied non-marker value plus explicit null.
``contains`` answers ``True``/``False`` or ``None`` (undecidable); an undecidable
answer is never treated as a definite one.  A concrete value region
(``Interval``, ``ValueSet``, ``Pattern``) never contains null; ``Everything``
(the declared wildcard) and ``Null`` do as stated.  The per-row construction
vocabulary lives in ``mountainash_rules.core.lowering``.
"""

from __future__ import annotations

import typing as t
from dataclasses import dataclass, field


class Region:
    """Base class of membership regions."""


@dataclass(frozen=True)
class Everything(Region):
    """The declared wildcard: no constraint (contains null)."""


@dataclass(frozen=True)
class Null(Region):
    """The set ``{null}``."""


@dataclass(frozen=True)
class NotNull(Region):
    """Every non-null value."""


@dataclass(frozen=True)
class Unknown(Region):
    """Not decidable; never empty."""


@dataclass(frozen=True)
class Interval(Region):
    """Closed interval over ordered values (a ``None`` endpoint is unbounded) minus a finite set."""

    lo: t.Any = None
    hi: t.Any = None
    excluded: frozenset = frozenset()


@dataclass(frozen=True)
class ValueSet(Region):
    """A finite set of values, or (``excluded``) every non-null value except them."""

    values: frozenset = frozenset()
    excluded: bool = False


@dataclass(frozen=True)
class Pattern(Region):
    """Strings matched by the registered pattern test of ``kind`` against ``payload``."""

    kind: str = "prefix"
    payload: str = ""


@dataclass(frozen=True)
class Condition(Region):
    """Values whose predicate outcome is in ``outcomes``.

    ``values`` is the exact pre-image (including ``None`` where mapped) when the
    predicate is finite; otherwise ``outcome_of`` evaluates the predicate.  With
    neither, membership is undecidable.
    """

    predicate_id: t.Any = None
    outcomes: frozenset = frozenset()
    values: frozenset | None = None
    outcome_of: t.Callable[[t.Any], int] | None = field(default=None, compare=False, hash=False)


EMPTY = ValueSet(frozenset())

_PATTERN_TESTS: dict[str, t.Callable[[str, t.Any], bool | None]] = {}


def register_pattern_test(kind: str, test: t.Callable[[str, t.Any], bool | None]) -> None:
    """Register the Python test deciding whether a string matches a pattern of ``kind``."""
    _PATTERN_TESTS[kind] = test


def contains(region: Region, value: t.Any, family: t.Any = None) -> bool | None:
    """Whether ``value`` (``None`` = explicit null) is in ``region``; ``None`` when undecidable.

    ``family`` is anything with ``reduce(value)``: a context value is read at the declared
    resolution before it is compared.
    """
    if value is not None and family is not None:
        value = family.reduce(value)
    if isinstance(region, Unknown):
        return None
    if isinstance(region, Everything):
        return True
    if isinstance(region, Null):
        return value is None
    if isinstance(region, NotNull):
        return value is not None
    if isinstance(region, ValueSet):
        if value is None:
            return False
        return (value not in region.values) if region.excluded else (value in region.values)
    if isinstance(region, Interval):
        if value is None:
            return False
        return (
            (region.lo is None or value >= region.lo)
            and (region.hi is None or value <= region.hi)
            and value not in region.excluded
        )
    if isinstance(region, Pattern):
        if not isinstance(value, str):
            return False
        test = _PATTERN_TESTS.get(region.kind)
        return None if test is None else test(value, region.payload)
    if isinstance(region, Condition):
        if region.values is not None:
            return value in region.values
        if region.outcome_of is not None:
            return region.outcome_of(value) in region.outcomes
        return None
    return None
