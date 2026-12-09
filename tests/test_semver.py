"""Port of runtime-core __tests__/semver.spec.ts (cases from devhints.io/semver)."""

import functools

import pytest

from module_federation.runtime.semver import satisfy

TABLE = [
    # tilde
    ("1.2.3", "~1.2.3", True), ("1.2.2", "~1.2.3", False), ("1.2.4", "~1.2.3", True), ("1.3.0", "~1.2.3", False),
    ("1.2.0", "~1.2", True), ("1.2.4", "~1.2", True), ("1.1.9", "~1.2", False), ("1.3.0", "~1.2", False),
    ("1.0.0", "~1", True), ("0.0.9", "~1", False), ("1.3.0", "~1", True), ("2.0.0", "~1", False),
    # caret
    ("1.2.3", "^1.2.3", True), ("1.2.2", "^1.2.3", False), ("1.2.4", "^1.2.3", True), ("2.0.0", "^1.2.3", False),
    ("0.2.3", "^0.2.3", True), ("0.2.2", "^0.2.3", False), ("0.2.5", "^0.2.3", True), ("0.3.0", "^0.2.3", False),
    ("0.0.1", "^0.0.1", True), ("0.0.0", "^0.0.1", False), ("0.0.2", "^0.0.1", False),
    ("1.2.0", "^1.2", True), ("1.3.3", "^1.2", True), ("1.1.9", "^1.2", False), ("2.0.0", "^1.2", False),
    ("1.0.0", "^1", True), ("0.0.9", "^1", False), ("1.3.0", "^1", True), ("2.0.0", "^1", False),
    # x ranges
    ("1.0.0", "1", True), ("0.0.9", "1", False), ("1.3.0", "1", True), ("2.0.0", "1", False),
    ("1.0.0", "*", True), ("0.0.9", "*", True), ("1.3.0", "*", True), ("2.0.0", "*", True),
    ("1.0.0", "x", True), ("0.0.9", "x", True), ("1.3.0", "x", True), ("2.0.0", "x", True),
    ("1.0.0", "1.x", True), ("0.0.9", "1.x", False), ("1.3.0", "1.x", True), ("2.0.0", "1.x", False),
    ("1.0.0", "1.*", True), ("0.0.9", "1.*", False), ("1.3.0", "1.*", True), ("2.0.0", "1.*", False),
    # simple ranges
    ("1.2.3", "1.2.3", True), ("1.2.2", "1.2.3", False), ("1.2.4", "1.2.3", False),
    ("1.2.3", "=1.2.3", True), ("1.2.2", "=1.2.3", False), ("1.2.4", "=1.2.3", False),
    ("1.2.3", ">1.2.3", False), ("1.2.2", ">1.2.3", False), ("1.2.4", ">1.2.3", True),
    ("1.2.3", "<1.2.3", False), ("1.2.2", "<1.2.3", True), ("1.2.4", "<1.2.3", False),
    ("1.2.3", ">=1.2.3", True), ("1.2.2", ">=1.2.3", False), ("1.2.4", ">=1.2.3", True),
    ("1.2.3", "<=1.2.3", True), ("1.2.2", "<=1.2.3", True), ("1.2.4", "<=1.2.3", False),
    # hyphen ranges
    ("1.2.3", "1.2.3 - 2.3.4", True), ("1.2.2", "1.2.3 - 2.3.4", False), ("1.3.3", "1.2.3 - 2.3.4", True),
    ("2.3.4", "1.2.3 - 2.3.4", True), ("2.3.5", "1.2.3 - 2.3.4", False),
    ("1.2.3", "1.2.3 - 2.3", True), ("1.2.2", "1.2.3 - 2.3", False), ("1.3.3", "1.2.3 - 2.3", True),
    ("2.3.9", "1.2.3 - 2.3", True), ("2.4.0", "1.2.3 - 2.3", False),
    ("1.2.3", "1.2.3 - 2", True), ("1.2.2", "1.2.3 - 2", False), ("1.3.3", "1.2.3 - 2", True),
    ("2.9.9", "1.2.3 - 2", True), ("3.0.0", "1.2.3 - 2", False),
    ("1.2.0", "1.2 - 2.3.0", True), ("1.1.0", "1.2 - 2.3.0", False), ("1.2.2", "1.2 - 2.3.0", True),
    ("1.3.3", "1.2 - 2.3.0", True), ("2.3.0", "1.2 - 2.3.0", True), ("2.4.0", "1.2 - 2.3.0", False),
    # pre-release, fixed
    ("1.2.3-prerelease+build", "1.2.3-prerelease+build", True), ("1.2.3-prerelease", "1.2.3-prerelease+build", True),
    ("4.0.0", "4.0.0-alpha.57", False), ("4.0.0-alpha.57", "4.0.0-alpha.57", True),
    ("4.0.0-alpha.58", "4.0.0-alpha.57", False), ("4.0.0-alpha.56", "4.0.0-alpha.57", False),
    # pre-release, caret
    ("4.0.0", "^4.0.0-alpha.57", True), ("4.0.0-alpha.58", "^4.0.0-alpha.57", True),
    ("4.0.0-alpha.56", "^4.0.0-alpha.57", False), ("4.0.0-beta.56", "^4.0.0-alpha.57", True),
    ("4.0.0-alpha.58", "^4.0.0-beta.57", False),
    # || alternatives (npm grammar, exercised by the runtime's satisfy)
    ("2.5.0", "^1.0.0 || ^2.0.0", True), ("3.0.0", "^1.0.0 || ^2.0.0", False),
]


@pytest.mark.parametrize(("version", "range_", "expected"), TABLE)
def test_satisfy(version, range_, expected):
    assert satisfy(version, range_) is expected


def test_sort_with_lte_comparator_keeps_every_element():
    array = ["1.2.3", "1.2.4", "1.2.0", "1.2.9"]
    ordered = sorted(array, key=functools.cmp_to_key(lambda a, b: 1 if satisfy(a, "<=" + b) else -1))
    assert sorted(ordered) == sorted(array)


def test_gte_zero_matches_any_version_like_npm():
    # Upstream answers False here; the port follows npm semver.
    assert satisfy("0.0.0", ">=0.0.0") is True
    assert satisfy("10.4.1", ">=0.0.0") is True
