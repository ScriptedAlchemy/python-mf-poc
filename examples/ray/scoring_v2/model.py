"""Estimate fulfillment time from the slowest picker in each wave of orders."""

from __federation__ import VERSION as VERSION
from warehouse import planning


def estimate_batch(payload: bytes) -> dict[str, int]:
    estimates = {}
    for queue in planning.decode(payload):
        # Each wave needs one minute for handoff, then two minutes per line on its longest order.
        picking = sum(1 + 2 * max(wave) for wave in planning.pick_waves(queue))
        estimates[queue.site] = 7 + picking
    return estimates
