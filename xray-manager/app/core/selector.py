from __future__ import annotations

import random
from typing import Any


def choose_ip(candidates: list[dict[str, Any]], exclude: set[str] | None = None) -> dict[str, Any]:
    excluded = exclude or set()
    eligible = [item for item in candidates
                if item.get("ip") not in excluded and float(item.get("weight", 0)) > 0]
    if not eligible:
        raise LookupError("no eligible IP candidates")
    return random.choices(
        eligible,
        weights=[float(item["weight"]) for item in eligible],
        k=1,
    )[0]
