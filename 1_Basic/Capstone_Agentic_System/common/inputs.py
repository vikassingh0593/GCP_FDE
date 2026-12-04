"""Input checks shared by every tool: one definition of a valid ID.

The model fills tool arguments, so every argument is untrusted. Each tool checks its inputs
here before any query runs: a malformed ID becomes an "invalid_argument" result the model can
correct, never a query. Formats match the data (data/tables/*.csv).

Numbers from the model can arrive as 40, 40.0 or "40" (function-call arguments travel as
JSON), so positive_int() accepts all three and nothing else.
"""

from __future__ import annotations

import re
from typing import Any

ORDER_ID = re.compile(r"^ORD-\d{5}$")              # ORD-78421
WAREHOUSE_ID = re.compile(r"^WH-[A-Z]{3}-\d{2}$")  # WH-BLR-01
SKU = re.compile(r"^SKU-\d{5}$")                   # SKU-74512
CHANGE_ID = re.compile(r"^CHG-\d{4}$")             # CHG-2311
# EV-<kind>-<key>-<6 hex>; keys contain hyphens, slashes and @ (EV-INV-WH-BLR-01/SKU-74512-3f9a1c).
EVIDENCE_ID = re.compile(r"EV-[A-Z]{2,4}-\S+?-[0-9a-f]{6}(?![0-9A-Za-z])")

PATTERNS = {"order_id": ORDER_ID, "warehouse_id": WAREHOUSE_ID, "sku": SKU, "change_id": CHANGE_ID}
EXAMPLES = {"order_id": "ORD-78421", "warehouse_id": "WH-BLR-01", "sku": "SKU-74512", "change_id": "CHG-2311"}


def clean_id(value: Any) -> str:
    """Trimmed, upper-case ID text ('ord-78421 ' -> 'ORD-78421'); the pattern check comes after."""
    return str(value or "").strip().upper()


def check_id(kind: str, value: Any) -> tuple[str | None, str | None]:
    """(clean ID, None) when valid; (None, a message the model can act on) when not.

    e.g. check_id("order_id", "ord-78421") -> ("ORD-78421", None)
         check_id("order_id", "78421")     -> (None, "order_id must look like ORD-78421, got '78421'")
    """
    cleaned = clean_id(value)
    if PATTERNS[kind].fullmatch(cleaned):
        return cleaned, None
    return None, f"{kind} must look like {EXAMPLES[kind]}, got {str(value)!r}"


def positive_int(value: Any, *, maximum: int | None = None) -> int | None:
    """40, 40.0 or '40' -> 40 (capped at maximum). Anything else (0, -1, 2.5, 'forty', True) -> None."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0 or not number.is_integer():
        return None
    number = int(number)
    return min(number, maximum) if maximum else number
