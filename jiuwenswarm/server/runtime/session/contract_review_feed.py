"""Cursor and view handling for the authorized native contract-review feed."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ReviewEventQuery:
    after: int
    limit: int
    wait_ms: int
    view_tag: str

    @classmethod
    def parse(cls, pairs: list[tuple[str, str]]) -> ReviewEventQuery:
        """Accept exactly one value for each public query field."""
        params = dict(pairs)
        if len(pairs) != 4 or params.keys() != {"after", "limit", "waitMs", "viewTag"}:
            raise ValueError("Invalid review event query fields")

        def number(key: str, minimum: int, maximum: int) -> int:
            raw = params[key]
            if len(raw) > len(str(maximum)) or not re.fullmatch(r"0|[1-9][0-9]*", raw):
                raise ValueError("Invalid review event query integer")
            value = int(raw)
            if not minimum <= value <= maximum:
                raise ValueError("Review event query integer out of range")
            return value

        tag = params["viewTag"]
        if not re.fullmatch(r"[0-9A-Fa-f]{64}", tag):
            raise ValueError("Invalid review event view tag")
        return cls(number("after", 0, (1 << 53) - 1), number("limit", 1, 128), number("waitMs", 0, 4000), tag.lower())


def review_view_tag(
    scope: tuple[str, str, str, str], hidden_cards: list[str], tasks: list[dict[str, Any]],
) -> str:
    """Hash the scope and live overlay, not durable row versions or sequences."""
    activity = {
        task["entity_id"]: task["payload"]["activity"]
        for task in tasks if "activity" in task["payload"]
    }
    encoded = json.dumps(["native-review-view-v1", scope, sorted(hidden_cards), activity],
                         sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def public_review_event_page(
    query: ReviewEventQuery, view: dict[str, Any], sequences: list[int],
) -> dict[str, Any]:
    """Match sequence receipts only to entities from the authorized current view."""
    high, tag = view["highSequence"], view["viewTag"]
    end = min(query.after + query.limit, high)
    reset = query.view_tag != tag or query.after > high or sequences != list(range(query.after + 1, end + 1))
    events = []
    if not reset and sequences:
        page = set(sequences)
        current = {
            item["sequence"]: item
            for bucket in ("members", "tasks", "cards") for item in view[bucket]
            if item["sequence"] in page
        }
        for sequence in sequences:
            event = {"sequence": sequence}
            if sequence in current:
                event["entity"] = current[sequence]
            events.append(event)
    return {
        "after": query.after, "nextSequence": query.after if reset else end,
        "highSequence": high, "viewTag": tag, "resetRequired": reset, "events": events,
    }


async def wait_for_review_head(read_head: Callable[[], int], after: int, deadline: float) -> None:
    """Wait for a scoped head change without keeping a read transaction open."""
    try:
        async with asyncio.timeout_at(deadline):
            while await asyncio.to_thread(read_head) == after:
                await asyncio.sleep(0.1)
    except (TimeoutError, sqlite3.Error, OSError):
        # A probe is only a wake-up hint; the authoritative read decides the response.
        return
