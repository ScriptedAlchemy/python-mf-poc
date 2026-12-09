"""Hand-rolled semver-ish parsing and range matching (potato mode)."""

from __future__ import annotations

import re
from dataclasses import dataclass


_VERSION_RE = re.compile(
    r"^v?(?P<major>\d+)(?:\.(?P<minor>\d+))?(?:\.(?P<patch>\d+))?"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+(?P<build>[0-9A-Za-z.-]+))?$"
)


@dataclass(frozen=True, order=True)
class Version:
    major: int
    minor: int = 0
    patch: int = 0
    pre: str = ""  # empty = release; non-empty sorts before release of same triple

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.pre}" if self.pre else base

    @classmethod
    def parse(cls, text: str) -> Version:
        m = _VERSION_RE.match(text.strip())
        if not m:
            raise ValueError(f"invalid version: {text!r}")
        return cls(
            major=int(m.group("major")),
            minor=int(m.group("minor") or 0),
            patch=int(m.group("patch") or 0),
            pre=(m.group("pre") or ""),
        )


def _satisfies_caret(req: Version, ver: Version) -> bool:
    # ^1.2.3 => >=1.2.3 <2.0.0 ; ^0.2.3 => >=0.2.3 <0.3.0 ; ^0.0.3 => >=0.0.3 <0.0.4
    if ver < req:
        return False
    if req.major > 0:
        return ver.major == req.major
    if req.minor > 0:
        return ver.major == 0 and ver.minor == req.minor
    return ver.major == 0 and ver.minor == 0 and ver.patch == req.patch


def _satisfies_tilde(req: Version, ver: Version) -> bool:
    # ~1.2.3 => >=1.2.3 <1.3.0
    if ver < req:
        return False
    return ver.major == req.major and ver.minor == req.minor


def satisfies(version: str, required: str | None) -> bool:
    """Return True if *version* satisfies *required* range.

    Supported: exact ``1.2.3``, ``^1.2.3``, ``~1.2.3``, ``>=1.2.3``, ``*`` / empty.
    """
    if not required or required.strip() in {"*", ""}:
        return True
    req = required.strip()
    ver = Version.parse(version)

    if req.startswith("^"):
        return _satisfies_caret(Version.parse(req[1:]), ver)
    if req.startswith("~"):
        return _satisfies_tilde(Version.parse(req[1:]), ver)
    if req.startswith(">="):
        return ver >= Version.parse(req[2:].strip())
    if req.startswith("==") or req.startswith("="):
        return ver == Version.parse(req.lstrip("=").strip())
    # bare version = exact
    return ver == Version.parse(req)


def pick_highest_compatible(candidates: list[str], required: str | None) -> str | None:
    """Pick the highest version among *candidates* that satisfies *required*."""
    ok = [v for v in candidates if satisfies(v, required)]
    if not ok:
        return None
    return str(max(Version.parse(v) for v in ok))
