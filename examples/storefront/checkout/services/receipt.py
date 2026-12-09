import tabulate


def render(quotes, subtotal, tax):
    rows = [[q["sku"], q["qty"], q["unit_cents"], q["total_cents"]] for q in quotes]
    rows += [["subtotal", None, None, subtotal], ["tax", None, None, tax], ["total", None, None, subtotal + tax]]
    return tabulate.tabulate(rows, headers=["sku", "qty", "unit", "cents"], tablefmt="github", intfmt=",", missingval="")
