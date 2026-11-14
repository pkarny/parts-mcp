"""Pure quoting logic: MOQ/multiples rounding, price tiers, price-break optimisation."""

from __future__ import annotations

import math
from typing import Any

# Statuses that block or seriously complicate an order
BLOCKING_STATUSES = {"CANNOT_BE_ORDERED", "INVALID", "NOT_IN_OFFER", "PRODUCT_BLOCKED"}
WARNING_STATUSES = {
    "ONLY_FOR_SPECIAL_ORDER",
    "AVAILABLE_WHILE_STOCKS_LAST",
    "MOQ_VALID_WHILE_STOCKS_LAST",
    "HARDLY_AVAILABLE",
    "EXTERNAL_WAREHOUSE",
    "DANGEROUS",
    "OVERSIZED",
}


def round_qty(qty: int, minimal: int | None, multiples: int | None) -> int:
    """Smallest quantity >= qty that satisfies TME's minimum and multiples."""
    minimal = int(minimal or 1)
    multiples = int(multiples or 1)
    q = max(int(qty), minimal, 1)
    if multiples > 1:
        q = int(math.ceil(q / multiples) * multiples)
    return q


def unit_price(tiers: list[dict], qty: int) -> float | None:
    """Price of the highest tier whose 'from' <= qty (first tier if below all)."""
    if not tiers:
        return None
    ordered = sorted(tiers, key=lambda t: t["from"] or 0)
    price = ordered[0]["price"]
    for t in ordered:
        if (t["from"] or 0) <= qty:
            price = t["price"]
    return price


def quote_line(
    *,
    requested: int,
    product: dict | None,
    price_stock: dict | None,
    optimize: bool = True,
    max_extra_cost: float = 0.0,
) -> dict[str, Any]:
    """Quote one line.

    optimize: move up to a higher price tier when the line total does not grow
    by more than max_extra_cost (0 = only when it is cheaper or equal).
    """
    flags: list[str] = []
    if product is None:
        return {"order_qty": 0, "unit_price": None, "line_total": None, "flags": ["UNKNOWN_SYMBOL"]}

    statuses = set(product.get("status") or [])
    flags += sorted(statuses & BLOCKING_STATUSES)
    flags += sorted(statuses & WARNING_STATUSES)

    minimal, multiples = product.get("minimal_amount"), product.get("multiples")
    qty = round_qty(requested, minimal, multiples)
    if qty != requested:
        flags.append(f"ROUNDED_UP_FROM_{requested}")

    tiers = (price_stock or {}).get("tiers") or []
    price = unit_price(tiers, qty)
    if price is None:
        flags.append("NO_PRICE")
        return {"order_qty": qty, "unit_price": None, "line_total": None, "flags": flags}

    total = round(qty * price, 4)
    best = (qty, price, total)
    if optimize:
        for t in sorted(tiers, key=lambda t: t["from"] or 0):
            if (t["from"] or 0) <= qty:
                continue
            q2 = round_qty(t["from"], minimal, multiples)
            p2 = unit_price(tiers, q2)
            t2 = round(q2 * p2, 4)
            if t2 <= best[2] + max_extra_cost + 1e-9 and t2 <= total + max_extra_cost + 1e-9:
                best = (q2, p2, t2)
        if best[0] != qty:
            flags.append(f"PRICE_BREAK_{qty}_TO_{best[0]}")

    qty, price, total = best
    next_tier = next((t for t in sorted(tiers, key=lambda t: t["from"] or 0) if (t["from"] or 0) > qty), None)

    stock = (price_stock or {}).get("stock")
    if stock is not None and stock < qty:
        flags.append(f"STOCK_SHORT_{stock}")

    return {
        "order_qty": qty,
        "unit_price": price,
        "line_total": round(total, 2),
        "stock": stock,
        "next_tier": (
            {
                "from": next_tier["from"],
                "price": next_tier["price"],
                "line_total": round(round_qty(next_tier["from"], minimal, multiples) * next_tier["price"], 2),
            }
            if next_tier
            else None
        ),
        "flags": flags,
    }
