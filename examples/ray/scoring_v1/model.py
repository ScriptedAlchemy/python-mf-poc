"""Estimate fulfillment time assuming the pickers divide all order lines evenly."""

import math

from __federation__ import VERSION as VERSION
from warehouse import planning


def estimate_batch(payload: bytes) -> dict[str, int]:
    return {
        queue.site: 5 + math.ceil(2 * sum(queue.lines) / queue.pickers)
        for queue in planning.decode(payload)
    }
