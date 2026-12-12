from mountainash_rules.core import regions as r


def test_domain_includes_explicit_null_and_concrete_regions_exclude_it():
    assert r.contains(r.Null(), None) is True
    assert r.contains(r.Everything(), None) is True
    assert r.contains(r.NotNull(), None) is False
    assert r.contains(r.ValueSet(frozenset({"EU"})), None) is False
    assert r.contains(r.Interval(3, 5), None) is False
    assert r.contains(r.Unknown(), "x") is None


def test_interval_open_sides_and_excluded_points():
    assert r.contains(r.Interval(None, 5), 4) is True
    assert r.contains(r.Interval(None, 5), 6) is False
    inside = r.Interval(3, 5, frozenset({4}))
    assert [r.contains(inside, v) for v in (3, 4, 5, 6)] == [True, False, True, False]


def test_exclusion_set_is_universal_over_non_null_values():
    nothing_excluded = r.ValueSet(frozenset(), excluded=True)
    assert r.contains(nothing_excluded, "EU") is True
    assert r.contains(nothing_excluded, None) is False
    assert r.contains(r.ValueSet(frozenset({"EU"}), excluded=True), "EU") is False


def test_pattern_uses_registered_test_and_unknown_kind_is_undecidable():
    r.register_pattern_test("t1-prefix", lambda value, payload: value.startswith(payload))
    assert r.contains(r.Pattern("t1-prefix", "EU-"), "EU-1") is True
    assert r.contains(r.Pattern("t1-prefix", "EU-"), 5) is False
    assert r.contains(r.Pattern("never-registered", "x"), "x") is None


def test_condition_pre_image_and_predicate_forms():
    finite = r.Condition("code", frozenset({1}), values=frozenset({"yes", None}))
    assert r.contains(finite, "yes") is True and r.contains(finite, None) is True
    assert r.contains(finite, "no") is False
    predicate = r.Condition("col", frozenset({1}), outcome_of=lambda v: 1 if v == 1 else -1)
    assert r.contains(predicate, 1) is True and r.contains(predicate, -1) is False
    assert r.contains(r.Condition("opaque", frozenset({1})), "x") is None
