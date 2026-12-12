"""Conformance 4: an intersection decided empty shares no value of the domain."""

import itertools

import pytest

from mountainash_rules.core import regions as reg
from mountainash_rules.core.dimension import DimensionsMetadata
from mountainash_rules.core.strategies import strategy_for

from tests.strategies.cases import CASES, MISSING


def _bound(case):
    """The case's dimension resolved through ``DimensionsMetadata`` so ``dim.field`` is the declared field."""
    return DimensionsMetadata(fields=(case.field,), dimensions=(case.dimension(),)).dimensions[0]


def _pairs():
    by_declaration = {}
    for case in CASES:  # only cases with the same complete field declaration and role pair up
        by_declaration.setdefault((repr(case.field), case.role), []).append(case)
    for group in by_declaration.values():
        yield from itertools.combinations_with_replacement(group, 2)


@pytest.mark.parametrize("left, right", list(_pairs()), ids=lambda c: getattr(c, "label", "?"))
def test_an_empty_intersection_has_no_shared_value_in_the_domain(left, right):
    domain = [v for v in dict.fromkeys(left.domain + right.domain) if v is not MISSING]
    dim_left, dim_right = _bound(left), _bound(right)
    view = reg.family_view(dim_left.field)
    for a, b in itertools.product(left.rules, right.rules):
        ra = strategy_for(left.strategy).region(dim_left, a, left.role)
        rb = strategy_for(right.strategy).region(dim_right, b, right.role)
        verdict = reg.is_empty(reg.intersect([ra, rb], view), view)
        if verdict is True:
            for v in domain:
                shared = (reg.contains(ra, v), reg.contains(rb, v))
                assert shared != (True, True), (left.label, a, right.label, b, v)
        if isinstance(ra, reg.Unknown) or isinstance(rb, reg.Unknown):
            assert verdict is not True
