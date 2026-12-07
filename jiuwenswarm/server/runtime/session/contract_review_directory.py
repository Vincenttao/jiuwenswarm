"""Read-only WorkSwarm projection of the released Hub/expert Agent Cards.

The coordinator is a separate role, never a specialty candidate. Discovery does
not authorize dispatch; Java's verified catalog routes remain authoritative.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx


_DISPLAY_NAMES = {
    "coordinator": "Agent-Hub · 会审协调员",
    "legal": "法务专家",
    "finance": "财务专家",
    "structure": "结构专家",
    "cost": "造价专家",
    "construction-management": "施工管理专家",
}


def _origin(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
        raise ValueError("directory entries require bare HTTP(S) origins")
    return value.rstrip("/")


def review_directory_entry(identity: str, role: str, origin: str, card: dict[str, Any]) -> dict[str, Any]:
    """Validate a Card binding and create the host's display-only projection."""
    origin = _origin(origin)
    if role not in {"coordinator", "member"}:
        raise ValueError("unknown directory role")
    if not isinstance(card, dict) or card.get("id") != identity or card.get("name") != identity:
        raise ValueError("Agent Card identity does not match the released directory")
    if card.get("url") != origin + "/a2a" or card.get("preferredTransport") != "JSONRPC":
        raise ValueError("Agent Card origin or transport does not match the released directory")
    return {
        "id": identity,
        "role": role,
        "kind": "coordinator" if role == "coordinator" else "member",
        "origin": origin,
        "displayName": _DISPLAY_NAMES["coordinator"] if role == "coordinator"
        else _DISPLAY_NAMES.get(identity, identity),
        "specialty": None if role == "coordinator" else identity,
        "countsAsProfessional": role == "member",
    }


async def read_review_directory(
    hub_id: str, hub_url: str, expert_origins: dict[str, str],
) -> dict[str, Any]:
    """Read the three independent HTTP Cards without turning Hub into a candidate."""
    bindings = [(hub_id, "coordinator", hub_url), *(
        (identity, "member", origin) for identity, origin in expert_origins.items()
    )]
    entries = []
    async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
        for identity, role, origin in bindings:
            origin = _origin(origin)
            response = await client.get(origin + "/.well-known/agent-card.json")
            response.raise_for_status()
            entries.append(review_directory_entry(identity, role, origin, response.json()))
    return {
        "entries": entries,
        "professionalCount": sum(entry["countsAsProfessional"] for entry in entries),
    }
