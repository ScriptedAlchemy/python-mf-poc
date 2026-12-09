"""Remote mathutil 1.0.0 — shared candidate (should lose to host 1.1.0 singleton)."""

INSTANCE_ID = "mathutil-remote-1.0.0"
_counter = 0


def add(a, b):
    global _counter
    _counter += 1
    return a + b


def mul(a, b):
    global _counter
    _counter += 1
    return a * b


def counter():
    return _counter


def identity():
    return INSTANCE_ID
