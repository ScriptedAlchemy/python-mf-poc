"""Port of runtime-core src/utils/semver (itself forked from vite-plugin-federation).

The JS source rewrites a range string with a pipeline of regex replacements,
then compares atoms with JavaScript's loose ``>``/``===``. Both are reproduced
here, including JS ``String.replace`` replacing only the first match.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any

_build_identifier = r"[0-9A-Za-z-]+"
_build = rf"(?:\+({_build_identifier}(?:\.{_build_identifier})*))"
_numeric_identifier = r"0|[1-9]\d*"
_numeric_identifier_loose = r"[0-9]+"
_non_numeric_identifier = r"\d*[a-zA-Z-][a-zA-Z0-9-]*"
_pre_release_identifier_loose = rf"(?:{_numeric_identifier_loose}|{_non_numeric_identifier})"
_pre_release_loose = rf"(?:-?({_pre_release_identifier_loose}(?:\.{_pre_release_identifier_loose})*))"
_pre_release_identifier = rf"(?:{_numeric_identifier}|{_non_numeric_identifier})"
_pre_release = rf"(?:-({_pre_release_identifier}(?:\.{_pre_release_identifier})*))"
_x_range_identifier = rf"{_numeric_identifier}|x|X|\*"
_x_range_plain = (
    rf"[v=\s]*({_x_range_identifier})(?:\.({_x_range_identifier})"
    rf"(?:\.({_x_range_identifier})(?:{_pre_release})?{_build}?)?)?"
)
_main_version_loose = rf"({_numeric_identifier_loose})\.({_numeric_identifier_loose})\.({_numeric_identifier_loose})"
_loose_plain = rf"[v=\s]*{_main_version_loose}{_pre_release_loose}?{_build}?"
_gtlt = r"((?:<|>)?=?)"
_lone_tilde = r"(?:~>?)"
_lone_caret = r"(?:\^)"
_main_version = rf"({_numeric_identifier})\.({_numeric_identifier})\.({_numeric_identifier})"
_full_plain = rf"v?{_main_version}{_pre_release}?{_build}?"


def _rx(source: str) -> re.Pattern[str]:
    return re.compile(source, re.ASCII)


HYPHEN_RANGE = _rx(rf"^\s*({_x_range_plain})\s+-\s+({_x_range_plain})\s*$")
COMPARATOR_TRIM = _rx(rf"(\s*){_gtlt}\s*({_loose_plain}|{_x_range_plain})")
TILDE_TRIM = _rx(rf"(\s*){_lone_tilde}\s+")
CARET_TRIM = _rx(rf"(\s*){_lone_caret}\s+")
STAR = _rx(r"(<|>)?=?\s*\*")
CARET = _rx(rf"^{_lone_caret}{_x_range_plain}$")
TILDE = _rx(rf"^{_lone_tilde}{_x_range_plain}$")
X_RANGE = _rx(rf"^{_gtlt}\s*{_x_range_plain}$")
COMPARATOR = _rx(rf"^{_gtlt}\s*({_full_plain})$|^$")
GTE0 = _rx(r"^\s*>=\s*0.0.0\s*$")
_WS = _rx(r"\s+")
_JS_NUMBER = _rx(r"^\s*[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\s*$")


def _js_number(value: Any) -> float:
    """JavaScript ``Number(string)`` for the inputs semver feeds it."""
    if isinstance(value, (int, float)):
        return float(value)
    text = "" if value is None else str(value)
    if not text.strip():
        return 0.0
    return float(text) if _JS_NUMBER.match(text) else math.nan


def _num(value: Any) -> int:
    return int(_js_number(value))


def is_x_version(version: str | None) -> bool:
    return not version or version.lower() == "x" or version == "*"


def _replace_first(pattern: re.Pattern[str], text: str, repl: str | Callable[..., str]) -> str:
    if callable(repl):
        return pattern.sub(lambda m: repl(m.group(0), *m.groups()), text, count=1)
    return pattern.sub(repl, text, count=1)


def parse_hyphen(range_: str) -> str:
    def repl(_all, from_, from_major, from_minor, from_patch, _fp, _fb, to, to_major, to_minor, to_patch, to_pre, _tb):
        if is_x_version(from_major):
            from_ = ""
        elif is_x_version(from_minor):
            from_ = f">={from_major}.0.0"
        elif is_x_version(from_patch):
            from_ = f">={from_major}.{from_minor}.0"
        else:
            from_ = f">={from_}"

        if is_x_version(to_major):
            to = ""
        elif is_x_version(to_minor):
            to = f"<{_num(to_major) + 1}.0.0-0"
        elif is_x_version(to_patch):
            to = f"<{to_major}.{_num(to_minor) + 1}.0-0"
        elif to_pre:
            to = f"<={to_major}.{to_minor}.{to_patch}-{to_pre}"
        else:
            to = f"<={to}"
        return f"{from_} {to}".strip()

    return _replace_first(HYPHEN_RANGE, range_, repl)


def parse_comparator_trim(range_: str) -> str:
    return _replace_first(COMPARATOR_TRIM, range_, r"\1\2\3")


def parse_tilde_trim(range_: str) -> str:
    return _replace_first(TILDE_TRIM, range_, r"\1~")


def parse_caret_trim(range_: str) -> str:
    return _replace_first(CARET_TRIM, range_, r"\1^")


def _caret(_all, major, minor, patch, pre, _build_):
    if is_x_version(major):
        return ""
    if is_x_version(minor):
        return f">={major}.0.0 <{_num(major) + 1}.0.0-0"
    if is_x_version(patch):
        if major == "0":
            return f">={major}.{minor}.0 <{major}.{_num(minor) + 1}.0-0"
        return f">={major}.{minor}.0 <{_num(major) + 1}.0.0-0"
    floor = f">={major}.{minor}.{patch}-{pre}" if pre else f">={major}.{minor}.{patch}"
    if major == "0":
        if minor == "0":
            return f"{floor} <{major}.{minor}.{_num(patch) + 1}-0"
        return f"{floor} <{major}.{_num(minor) + 1}.0-0"
    return f"{floor} <{_num(major) + 1}.0.0-0"


def parse_carets(range_: str) -> str:
    return " ".join(_replace_first(CARET, part, _caret) for part in _WS.split(range_.strip()))


def _tilde(_all, major, minor, patch, pre, _build_):
    if is_x_version(major):
        return ""
    if is_x_version(minor):
        return f">={major}.0.0 <{_num(major) + 1}.0.0-0"
    if is_x_version(patch):
        return f">={major}.{minor}.0 <{major}.{_num(minor) + 1}.0-0"
    if pre:
        return f">={major}.{minor}.{patch}-{pre} <{major}.{_num(minor) + 1}.0-0"
    return f">={major}.{minor}.{patch} <{major}.{_num(minor) + 1}.0-0"


def parse_tildes(range_: str) -> str:
    return " ".join(_replace_first(TILDE, part, _tilde) for part in _WS.split(range_.strip()))


def _x_range(ret, gtlt, major, minor, patch, _pre, _build_):
    is_x_major = is_x_version(major)
    is_x_minor = is_x_major or is_x_version(minor)
    is_x_patch = is_x_minor or is_x_version(patch)
    if gtlt == "=" and is_x_patch:
        gtlt = ""
    pre = ""
    if is_x_major:
        return "<0.0.0-0" if gtlt in (">", "<") else "*"
    if gtlt and is_x_patch:
        if is_x_minor:
            minor = 0
        patch = 0
        if gtlt == ">":
            gtlt = ">="
            if is_x_minor:
                major, minor, patch = _num(major) + 1, 0, 0
            else:
                minor, patch = _num(minor) + 1, 0
        elif gtlt == "<=":
            gtlt = "<"
            if is_x_minor:
                major = _num(major) + 1
            else:
                minor = _num(minor) + 1
        if gtlt == "<":
            pre = "-0"
        return f"{gtlt}{major}.{minor}.{patch}{pre}"
    if is_x_minor:
        return f">={major}.0.0{pre} <{_num(major) + 1}.0.0-0"
    if is_x_patch:
        return f">={major}.{minor}.0{pre} <{major}.{_num(minor) + 1}.0-0"
    return ret


def parse_x_ranges(range_: str) -> str:
    return " ".join(_replace_first(X_RANGE, part.strip(), _x_range) for part in _WS.split(range_))


def parse_star(range_: str) -> str:
    return _replace_first(STAR, range_.strip(), "")


def parse_gte0(comparator: str) -> str:
    return _replace_first(GTE0, comparator.strip(), "")


def _parse_comparator_string(range_: str) -> str:
    return parse_star(parse_x_ranges(parse_tildes(parse_carets(range_))))


def _parse_range(range_: str) -> str:
    parsed = parse_caret_trim(parse_tilde_trim(parse_comparator_trim(parse_hyphen(range_.strip()))))
    return " ".join(_WS.split(parsed))


def _js_gt(a: Any, b: Any) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return a > b
    x, y = _js_number(a), _js_number(b)
    return not (math.isnan(x) or math.isnan(y)) and x > y


def _number_or_self(atom: Any) -> Any:
    """JS ``Number(atom) || atom``: NaN and 0 are falsy, so the string survives."""
    number = _js_number(atom)
    return atom if math.isnan(number) or number == 0 else number


def _compare_atom(range_atom: Any, version_atom: Any) -> int:
    range_atom = _number_or_self(range_atom)
    version_atom = _number_or_self(version_atom)
    if _js_gt(range_atom, version_atom):
        return 1
    if type(range_atom) is type(version_atom) and range_atom == version_atom:
        return 0
    return -1


class _Atom:
    __slots__ = ("operator", "version", "major", "minor", "patch", "pre_release")

    def __init__(self, match: re.Match[str]) -> None:
        operator, _, major, minor, patch, pre = match.group(1, 2, 3, 4, 5, 6)
        self.operator = operator
        self.major, self.minor, self.patch = major, minor, patch
        self.version = f"{major}.{minor}.{patch}" + (f"-{pre}" if pre else "")
        self.pre_release = pre.split(".") if pre is not None else None


def _compare_pre_release(range_atom: _Atom, version_atom: _Atom) -> int:
    rp, vp = range_atom.pre_release, version_atom.pre_release
    if rp is None and vp:
        return 1
    if rp and vp is None:
        return -1
    if rp is None and vp is None:
        return 0
    rp = rp or []
    vp = vp or []
    for i in range(len(rp) + 1):
        r = rp[i] if i < len(rp) else None
        v = vp[i] if i < len(vp) else None
        if r == v:
            continue
        if r is None and v is None:
            return 0
        if not r:
            return 1
        if not v:
            return -1
        return _compare_atom(r, v)
    return 0


def _compare_version(range_atom: _Atom, version_atom: _Atom) -> int:
    return (
        _compare_atom(range_atom.major, version_atom.major)
        or _compare_atom(range_atom.minor, version_atom.minor)
        or _compare_atom(range_atom.patch, version_atom.patch)
        or _compare_pre_release(range_atom, version_atom)
    )


def _compare(range_atom: _Atom, version_atom: _Atom) -> bool:
    op = range_atom.operator
    if op is None:
        return True
    if op in ("", "="):
        return range_atom.version == version_atom.version
    if op == ">":
        return _compare_version(range_atom, version_atom) < 0
    if op == ">=":
        return range_atom.version == version_atom.version or _compare_version(range_atom, version_atom) < 0
    if op == "<":
        return _compare_version(range_atom, version_atom) > 0
    if op == "<=":
        return range_atom.version == version_atom.version or _compare_version(range_atom, version_atom) > 0
    return False


def satisfy(version: str, range_: str) -> bool:
    if not version:
        return False
    extracted = COMPARATOR.match(version)
    if not extracted:
        return False
    version_atom = _Atom(extracted)

    for or_range in range_.split("||"):
        trimmed = or_range.strip()
        if not trimmed or trimmed in ("*", "x"):
            return True
        try:
            parsed = _parse_range(trimmed)
            if not parsed.strip():
                return True
            comparator_string = " ".join(_parse_comparator_string(part) for part in parsed.split(" "))
            if not comparator_string.strip():
                return True
            comparators = [c for c in (parse_gte0(c) for c in _WS.split(comparator_string)) if c]
            if not comparators:
                # Upstream `continue`s here, so ">=0.0.0" matches nothing. npm semver
                # reads ">=0.0.0" as "any version"; this port follows npm.
                return True
            ok = True
            for comparator in comparators:
                match = COMPARATOR.match(comparator)
                if not match or not _compare(_Atom(match), version_atom):
                    ok = False
                    break
            if ok:
                return True
        except Exception:  # noqa: BLE001 - the JS source logs and treats the sub-range as unsatisfied
            continue
    return False


def is_legally_version(version: str) -> bool:
    return bool(
        re.match(
            r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?"
            r"(\+[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$",
            version,
            re.ASCII,
        )
    )
