"""Membership regions over concrete field values plus explicit null.

The analysis domain is every supplied non-marker value plus explicit null.
``contains`` answers ``True``/``False`` or ``None`` (undecidable); an undecidable
answer is never treated as a definite one.  A concrete value region
(``Interval``, ``ValueSet``, ``Pattern``) never contains null; ``Everything``
(the declared wildcard) and ``Null`` do as stated.  The per-row construction
vocabulary lives in ``mountainash_rules.core.lowering``.

``intersect`` and ``is_empty`` decide whether several regions share a value.  Only
a definite ``True`` from ``is_empty`` is ever acted on; ``Unknown`` regions and
undecidable pairs answer ``None``.
"""

from __future__ import annotations

import re
import typing as t
from dataclasses import dataclass, field

if t.TYPE_CHECKING:
    from mountainash_rules.core.dimension import ContextField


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


class FamilyView(t.Protocol):
    """What emptiness analysis needs from a field's type family."""

    def successor(self, value: t.Any) -> t.Any:
        """The next value of the field's type; raises ``ValueError`` when the family cannot step."""
        ...


@dataclass(frozen=True)
class _FieldFamily:
    field: ContextField

    def successor(self, value: t.Any) -> t.Any:
        from mountainash_rules.core.type_families import type_family

        return type_family(self.field.data_type).successor(self.field, value)


def family_view(field: ContextField) -> FamilyView:
    """The ``FamilyView`` of a declared context field."""
    return _FieldFamily(field)


_PREFIX_REGEX = re.compile(r"^\^([A-Za-z0-9_ \-]*)$")


def _as_prefix(pattern: Pattern) -> Pattern:
    """A plain ``^literal`` regex is exactly the prefix of that literal; anything else is unchanged."""
    if pattern.kind == "regex":
        found = _PREFIX_REGEX.match(pattern.payload)
        if found is not None:
            return Pattern("prefix", found.group(1))
    return pattern


def _pull_back(condition: Condition, other: Region) -> Region:
    """A finite ``Condition`` keeps the pre-image values ``other`` contains; ``None`` is a value like any other."""
    assert condition.values is not None
    kept = []
    for value in condition.values:
        inside = contains(other, value)
        if inside is None:
            return Unknown()
        if inside:
            kept.append(value)
    if not kept:
        return EMPTY
    if kept == [None]:
        return Null()
    return Condition(condition.predicate_id, condition.outcomes, frozenset(kept), condition.outcome_of)


def _meet(a: Region, b: Region) -> Region:
    if isinstance(a, Unknown) or isinstance(b, Unknown):
        return Unknown()
    if isinstance(a, Everything):
        return b
    if isinstance(b, Everything):
        return a
    # a finite set filters the other side exactly
    for x, y in ((a, b), (b, a)):
        if isinstance(x, ValueSet) and not x.excluded:
            kept = []
            for value in x.values:
                inside = contains(y, value)
                if inside is None:
                    return Unknown()
                if inside:
                    kept.append(value)
            return ValueSet(frozenset(kept))
    # so does the exact pre-image of a finite predicate, which keeps its null witness
    for x, y in ((a, b), (b, a)):
        if isinstance(x, Condition) and x.values is not None and not (isinstance(y, Condition) and y.values is None):
            return _pull_back(x, y)
    for x, y in ((a, b), (b, a)):
        if isinstance(x, Null):
            inside = contains(y, None)
            if inside is None:
                return Unknown()
            return Null() if inside else EMPTY
    if isinstance(a, NotNull):
        return b
    if isinstance(b, NotNull):
        return a
    if isinstance(a, Interval) and isinstance(b, Interval):
        lo = b.lo if a.lo is None else (a.lo if b.lo is None else max(a.lo, b.lo))
        hi = b.hi if a.hi is None else (a.hi if b.hi is None else min(a.hi, b.hi))
        if lo is not None and hi is not None and lo > hi:
            return EMPTY
        return Interval(lo, hi, a.excluded | b.excluded)
    for x, y in ((a, b), (b, a)):
        if isinstance(x, Interval) and isinstance(y, ValueSet) and y.excluded:
            return Interval(x.lo, x.hi, x.excluded | y.values)
    if isinstance(a, ValueSet) and isinstance(b, ValueSet):  # both excluded
        return ValueSet(a.values | b.values, True)
    if isinstance(a, Pattern) and isinstance(b, Pattern):
        if a == b:
            return a
        if {a.kind, b.kind} == {"regex", "prefix"}:
            a, b = _as_prefix(a), _as_prefix(b)
        if a.kind == b.kind == "prefix":
            if b.payload.startswith(a.payload):
                return b
            if a.payload.startswith(b.payload):
                return a
            return EMPTY
        return Unknown()
    if isinstance(a, Condition) and isinstance(b, Condition) and a.predicate_id == b.predicate_id:
        both = a.outcomes & b.outcomes
        return EMPTY if not both else Condition(a.predicate_id, both, outcome_of=a.outcome_of)
    return Unknown()


def intersect(regions: t.Sequence[Region], family: FamilyView | None = None) -> Region:
    """The n-way intersection; ``Unknown`` pairs are held pending and a definite empty result dominates them.

    The result may be a finite union such as an ``Interval`` minus a ``ValueSet``; ``is_empty`` decides it.
    """
    accumulated: Region = Everything()
    pending: list[Region] = []
    for region in regions:
        met = _meet(accumulated, region)
        if isinstance(met, Unknown):
            pending.append(region)
        else:
            accumulated = met
    if is_empty(accumulated, family) is True:
        return EMPTY
    for region in pending:
        met = _meet(accumulated, region)
        if not isinstance(met, Unknown) and is_empty(met, family) is True:
            return EMPTY
    return Unknown() if pending else accumulated


def _interval_empty(region: Interval, family: FamilyView | None) -> bool | None:
    if region.lo is not None and region.hi is not None and region.lo > region.hi:
        return True
    if not region.excluded or region.lo is None or region.hi is None:
        return False  # an unbounded side or no exclusions: at least an endpoint remains
    if family is None:
        return None
    point = region.lo
    try:
        for _ in range(len(region.excluded) + 1):  # at most |excluded| + 1 candidates need testing
            if point > region.hi:
                return True
            if point not in region.excluded:
                return False
            point = family.successor(point)
    except ValueError:
        return None
    return point > region.hi


def is_empty(region: Region, family: FamilyView | None = None) -> bool | None:
    """Whether ``region`` holds no value: ``None`` when undecidable, never treated as empty."""
    if isinstance(region, Unknown):
        return None
    if isinstance(region, ValueSet):
        return False if region.excluded else not region.values
    if isinstance(region, Interval):
        return _interval_empty(region, family)
    if isinstance(region, Condition):
        return not region.values if region.values is not None else not region.outcomes
    return False
