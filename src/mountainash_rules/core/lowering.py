"""Cell-lowering vocabulary shared by every strategy definition and field family.

A *region* here is the per-row construction description of what one rule cell
covers on one field: ``point``, ``bounds``, ``any_value``, ``matches`` or
``outcome`` (plus ``members`` for a union of points and ``negation`` for the
negated forms that live in their own table column).  Operands are Python values
or Mountainash expressions over the rule relation, so construction and semantic
tests share one vocabulary.  Membership analysis over concrete values lives in
``mountainash_rules.core.regions``.
"""

from __future__ import annotations

import typing as t
from dataclasses import dataclass

from mountainash_rules.core.constants import MatchStrategy


class Region:
    """Base class of the semantic region vocabulary."""


@dataclass(frozen=True)
class Point(Region):
    """One value: an ordered one-point bounds or an unordered named value."""

    value: t.Any
    wildcard: t.Any = False


@dataclass(frozen=True)
class Bounds(Region):
    """Closed bounds; an endpoint of ``None`` is unbounded (the type bound)."""

    low: t.Any = None
    high: t.Any = None
    low_wildcard: t.Any = False
    high_wildcard: t.Any = False


@dataclass(frozen=True)
class Members(Region):
    """Union of point matches over a set of values."""

    values: t.Any
    wildcard: t.Any = False


@dataclass(frozen=True)
class AnyValue(Region):
    """No constraint: every piece, or ternary unknown for a truthy condition."""


@dataclass(frozen=True)
class Matches(Region):
    """A pattern condition: outcome 1 on a match, -1 otherwise, 0 when unknown."""

    pattern: t.Any
    strategy: MatchStrategy | None = None
    wildcard: t.Any = False


@dataclass(frozen=True)
class Outcome(Region):
    """A required ternary outcome.  ``condition`` records the pattern it derives from."""

    value: t.Any
    wildcard: t.Any = False
    condition: Matches | None = None


@dataclass(frozen=True)
class Negation(Region):
    """Negated match, stored in its own table column carrying the authored value."""

    region: Region


@dataclass(frozen=True)
class Unsatisfiable(Region):
    """Structurally empty coverage or conditions."""

    reason: str
    kind: t.ClassVar[str] = "unsatisfiable_rule"


def point(value: t.Any, *, wildcard: t.Any = False) -> Point:
    return Point(value, wildcard)


def bounds(
    low: t.Any = None,
    high: t.Any = None,
    *,
    low_wildcard: t.Any = False,
    high_wildcard: t.Any = False,
) -> Bounds:
    return Bounds(low, high, low_wildcard, high_wildcard)


def members(values: t.Any, *, wildcard: t.Any = False) -> Members:
    return Members(values, wildcard)


def any_value() -> AnyValue:
    return AnyValue()


def matches(
    pattern: t.Any,
    strategy: MatchStrategy | None = None,
    *,
    wildcard: t.Any = False,
) -> Matches:
    return Matches(pattern, strategy, wildcard)


def outcome(value: t.Any, *, wildcard: t.Any = False) -> Outcome:
    return Outcome(value, wildcard)


def negation(region: Region) -> Negation:
    return Negation(region)


def unsatisfiable(reason: str) -> Unsatisfiable:
    """The named interface prevalidation and construction share for empty coverage."""
    return Unsatisfiable(reason)
