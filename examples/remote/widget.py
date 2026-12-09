"""Exposed remote.widget — plain Python, no federation imports."""

import mathutil


def render():
    total = mathutil.add(2, 3)
    product = mathutil.mul(4, 5)
    return f"widget(add={total}, mul={product}, math={mathutil.identity()})"


def mathutil_instance_id():
    return mathutil.INSTANCE_ID


def mathutil_object_id():
    return id(mathutil)
