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


def choose_distinct_ips(candidates: list[dict[str, Any]], count: int,
                        exclude: set[str] | None = None) -> list[dict[str, Any]]:
    """Select count unique weighted candidates without replacement."""
    if count < 1:
        raise ValueError("count must be positive")
    remaining = [item for item in candidates
                 if item.get("ip") not in (exclude or set()) and float(item.get("weight", 0)) > 0]
    if len({str(item.get("ip")) for item in remaining}) < count:
        raise LookupError(f"need {count} distinct eligible IPs; only {len({str(item.get('ip')) for item in remaining})} available")
    selected: list[dict[str, Any]] = []
    while len(selected) < count:
        candidate = choose_ip(remaining)
        selected.append(candidate)
        remaining = [item for item in remaining if item.get("ip") != candidate.get("ip")]
    return selected
