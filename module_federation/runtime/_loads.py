"""Context-local frames for actual remote loads, distinct from resolver probes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .core import ModuleFederation


@dataclass(eq=False, frozen=True)
class LoadFrame:
    origin: ModuleFederation
    request: str
    parent: LoadFrame | None


_current: ContextVar[LoadFrame | None] = ContextVar("federation_remote_load", default=None)


def current_load() -> LoadFrame | None:
    return _current.get()


@contextmanager
def load_frame(origin: ModuleFederation, request: str) -> Iterator[LoadFrame]:
    frame = LoadFrame(origin, request, _current.get())
    token = _current.set(frame)
    try:
        yield frame
    finally:
        _current.reset(token)
