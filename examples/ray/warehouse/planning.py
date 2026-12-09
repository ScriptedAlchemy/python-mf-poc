"""Decode warehouse queue snapshots and allocate orders to parallel pickers."""

import more_itertools
import umsgpack
from __federation__ import VERSION as VERSION

from .queue_state import Queue


def decode(payload: bytes) -> list[Queue]:
    rows = umsgpack.unpackb(payload)
    return [Queue(row["site"], row["pickers"], tuple(row["lines"])) for row in rows]


def pick_waves(queue: Queue):
    """One order per picker. The next wave starts when every picker returns."""
    return more_itertools.chunked(queue.lines, queue.pickers)
