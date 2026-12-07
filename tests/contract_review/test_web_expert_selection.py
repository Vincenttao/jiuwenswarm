"""Local desktop routing selects installed assets before ordinary Work/Team startup."""
from contextvars import Context
from types import SimpleNamespace

import pytest

from jiuwenswarm.server.runtime.session import contract_review_experts as routing


@pytest.mark.parametrize(("mode", "field", "asset"), [
    ("agent.work.normal", "agent_template_name", "demo-contract-hub"),
    ("team.work.normal", "agent_group_name", "demo-contract-review-team"),
])
def test_review_selection(monkeypatch, tmp_path, mode, field, asset):
    from jiuwenswarm.server.runtime import extension_package_manager as packages
    from jiuwenswarm.server.runtime.session import session_metadata

    monkeypatch.setattr(routing, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(routing, "is_enterprise", lambda: False)
    (tmp_path / "contract-review-local-demo.json").touch()
    monkeypatch.setattr(packages, "is_agent_template_installed", lambda name: name == asset)
    monkeypatch.setattr(packages, "is_agent_group_installed", lambda name: name == asset)
    meta = {}
    monkeypatch.setattr(session_metadata, "get_session_metadata", lambda sid: meta)
    pdf = {"path": "/session/uploads/contract.pdf"}
    params = {"mode": mode, "files": {"uploaded_documents": [pdf]}, "media_items": [pdf]}
    req = SimpleNamespace(channel_id="web", session_id="test", request_id="turn", params=params)
    for query, expected in [
        ("违约责任有哪些？", None),
        ("请问合同审核有哪些步骤？", None),
        ("请帮我摘要，不要审核合同", None),
        ("请组织法务和财务专家审核这份合同", asset),
    ]:
        params["query"] = query
        token = routing.prepare_expert_turn(req)
        try:
            assert params.get(field) == expected
            assert Context().run(routing.tool_review_turn, req.session_id)[2] == (pdf["path"],)
            assert Context().run(routing.tool_review_turn, "other") is None
        finally:
            routing.finish_expert_turn(token)
    params[field] = "my-selection"
    routing.finish_expert_turn(routing.prepare_expert_turn(req))
    assert params.pop(field) == "my-selection"
    meta["message_count"] = 2
    routing.finish_expert_turn(routing.prepare_expert_turn(req))
    assert field not in params
