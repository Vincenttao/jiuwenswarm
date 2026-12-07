"""Local demo expert selection on the ordinary WorkSwarm web execution path."""
import logging
from contextvars import ContextVar
from pathlib import Path
from threading import Lock

from jiuwenswarm.common.paths import get_config_dir
from jiuwenswarm.enterprise import is_enterprise
from .contract_review_conversation import ConversationClassifier

# Tools get their source from the executing request, never from model arguments.
review_turn = ContextVar("contract_review_web_turn", default=None)


# A prewarmed single Agent can execute tools in its own asyncio context.
_active_turns = {}
_turn_lock = Lock()


def tool_review_turn(session_id):
    with _turn_lock:
        active = _active_turns.get(session_id, {})
        inherited = review_turn.get()
        if inherited and active.get(inherited[1]) == inherited:
            return inherited
        if len(active) == 1:
            return next(iter(active.values()))
        return None


def finish_expert_turn(token):
    sid, rid, _, _ = review_turn.get()
    with _turn_lock:
        active = _active_turns[sid]
        active.pop(rid, None)
        if not active:
            del _active_turns[sid]
    review_turn.reset(token)


def prepare_expert_turn(request):
    if request.channel_id != "web" or not request.session_id or is_enterprise():
        return None
    if not (get_config_dir() / "contract-review-local-demo.json").is_file():
        return None
    params = request.params
    if not isinstance(params, dict):
        return None
    query = str(params.get("query") or params.get("content") or "").split("【上传文档", 1)[0].strip()
    files = params.get("files") or {}
    media = params.get("media_items")
    items = list(media) if isinstance(media, list) else []
    if isinstance(files, dict):
        for group in files.values():
            if isinstance(group, list):
                items.extend(group)
    elif isinstance(files, list):
        items.extend(files)
    paths = tuple(dict.fromkeys(item["path"] for item in items if isinstance(item, dict)
                                and isinstance(item.get("path"), str)
                                and Path(item["path"]).suffix.lower() == ".pdf"))
    mode = params.get("mode")
    if (mode in ("team", "team.work.normal", "agent", "agent.work.normal", None)
            and (paths or "DEMO-C1" in query)
            and any(word in query for word in ("合同", "协议", "DEMO-C1"))
            and not any(word in query for word in ("不要审核", "不要审查", "无需会审", "不要会审"))
            and not ConversationClassifier._is_question(query)
            and ConversationClassifier._is_concrete_delegation(query)):
        from jiuwenswarm.server.runtime import extension_package_manager as packages
        from .session_metadata import get_session_metadata

        meta = get_session_metadata(request.session_id) or {}
        occupied = (meta.get("message_count") or meta.get("team_name") or meta.get("agent_group_name")
                    or (meta.get("session_equipment") or {}).get("agent_template_name")
                    or "agent_template_name" in params or "agent_group_name" in params)
        if not occupied:
            if mode in ("team", "team.work.normal"):
                if packages.is_agent_group_installed("demo-contract-review-team"):
                    params["agent_group_name"] = "demo-contract-review-team"
            elif packages.is_agent_template_installed("demo-contract-hub"):
                params["agent_template_name"] = "demo-contract-hub"
            selected = params.get("agent_group_name") or params.get("agent_template_name")
            if selected:
                logging.getLogger(__name__).info("Contract review expert selected session=%s package=%s",
                                                 request.session_id, selected)
    turn = (request.session_id, request.request_id, paths, query)
    with _turn_lock:
        _active_turns.setdefault(request.session_id, {})[request.request_id] = turn
    return review_turn.set(turn)
