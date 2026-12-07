from __future__ import annotations

import pytest

from jiuwenswarm.server.runtime.session.contract_review_directory import review_directory_entry


def _card(identity: str, origin: str = "https://hub.example.test") -> dict:
    return {"id": identity, "name": identity, "url": origin + "/a2a", "preferredTransport": "JSONRPC"}


def test_host_display_mapping_separates_coordinator_from_professional_members() -> None:
    hub = review_directory_entry("stable-hub-42", "coordinator", "https://hub.example.test", _card("stable-hub-42"))
    legal = review_directory_entry("legal", "member", "https://legal.example.test",
                                  _card("legal", "https://legal.example.test"))
    assert hub["displayName"] == "Agent-Hub · 会审协调员"
    assert hub["countsAsProfessional"] is False and hub["specialty"] is None
    assert legal["displayName"] == "法务专家" and legal["countsAsProfessional"] is True


@pytest.mark.parametrize("field,value", [("id", "other"), ("name", "other"), ("url", "https://evil.example.test/a2a")])
def test_card_identity_and_origin_mismatch_fail_closed(field: str, value: str) -> None:
    card = _card("stable-hub")
    card[field] = value
    with pytest.raises(ValueError):
        review_directory_entry("stable-hub", "coordinator", "https://hub.example.test", card)
