"""Host mathutil 1.1.0 — shared provider (compatible with ^1.0.0)."""

INSTANCE_ID = "mathutil-host-1.1.0"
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
