"""Three-way conversational routing before ordinary Agent execution."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .contract_review_conversation_store import ConversationIntakeStore, ConversationMessage, Delegation


@dataclass(frozen=True, slots=True)
class Classification:
    kind: str
    structured_output: dict[str, Any] | None = None


_CLASSIFIER_PROMPT = """Classify the user's original message into exactly one kind:
- ASK: an ordinary question or conversational request that the current agent can answer directly.
- CLARIFY: the user may want professional work, but the goal, object, or requested deliverable is unclear.
- DELEGATE: a concrete professional review, audit, expert analysis, or multi-expert deliverable.
Do not classify based on keywords alone. Attachments alone are not delegation. Questions about a professional
subject remain ASK. Return only JSON: {"kind":"ASK|CLARIFY|DELEGATE","question":"clarifying question when needed"}.
"""


class ConversationClassifier:
    """Use safe deterministic decisions first, then a bounded structured model call."""

    def __init__(self, model: Any = None) -> None:
        self._model = model

    async def classify(self, content: str, materials: list[dict[str, Any]]) -> Classification:
        text = content.strip()
        if not text:
            return Classification("CLARIFY", {"question": "请说明希望对这些材料完成什么任务，以及预期交付结果。"})
        if self._is_concrete_delegation(text):
            if materials:
                return Classification("DELEGATE")
            return Classification("CLARIFY", {"question": self._clarifying_question(text)})
        if self._is_question(text) or self._is_small_talk(text):
            return Classification("ASK")
        if self._model is None:
            return Classification("CLARIFY", {"question": self._clarifying_question(text)})
        try:
            from openjiuwen.core.foundation.llm.schema.message import UserMessage

            response = await self._model.invoke(
                [UserMessage(content=f"{_CLASSIFIER_PROMPT}\nMaterials: {len(materials)}\nUser: {text}")],
                max_tokens=300,
                temperature=0,
            )
            raw = getattr(response, "content", None) or str(response)
            parsed = self._parse(raw)
            if parsed is not None:
                return parsed
        except Exception:
            # Classification failure must not silently create professional work.
            pass
        return Classification("CLARIFY", {"question": self._clarifying_question(text)})

    @staticmethod
    def _parse(raw: str) -> Classification | None:
        candidate = raw.strip()
        if candidate.startswith("```"):
            candidate = re.sub(r"^```(?:json)?\s*|\s*```$", "", candidate, flags=re.IGNORECASE)
        try:
            body = json.loads(candidate)
        except (TypeError, ValueError):
            match = re.search(r"\{[\s\S]*\}", candidate)
            if match is None:
                return None
            try:
                body = json.loads(match.group(0))
            except (TypeError, ValueError):
                return None
        if not isinstance(body, dict) or body.get("kind") not in ("ASK", "CLARIFY", "DELEGATE"):
            return None
        kind = body["kind"]
        output = {"question": body["question"].strip()} if kind == "CLARIFY" and isinstance(
            body.get("question"), str,
        ) and body["question"].strip() else None
        return Classification(kind, output)

    @staticmethod
    def _is_question(text: str) -> bool:
        return bool(
            text.endswith(("?", "？"))
            or re.match(r"^(如何|怎么|怎样|什么是|为什么|是否|请问|合同.*(?:是什么|有哪些|如何|怎么))", text)
            or re.search(r"(?:吗|呢)[？?]?$", text)
        )

    @staticmethod
    def _is_small_talk(text: str) -> bool:
        return text.lower() in {"hi", "hello", "hey", "你好", "您好", "谢谢", "早上好", "晚上好"}

    @staticmethod
    def _is_concrete_delegation(text: str) -> bool:
        if ConversationClassifier._is_question(text) and not re.match(r"^(?:请|麻烦|帮我|给我|委托|委派)", text):
            return False
        action = re.search(r"(?:审查|审核|会审|评审|核查|复核|委派|交给专家|出具(?:专业|审查|评审)?(?:意见|报告))", text)
        deliverable = re.search(r"(?:合同|协议|条款|文件|材料|风险|合规|法律|财务|技术|专业|专家|意见|报告)", text)
        return bool(action and deliverable)

    @staticmethod
    def _clarifying_question(text: str) -> str:
        if re.search(r"合同|协议|条款|审查|会审|评审|专家", text):
            return "请说明希望审查或处理的具体材料，以及需要重点核对的条款或交付结果。"
        return "请补充希望完成的具体任务、处理对象和预期结果。"


@dataclass(frozen=True, slots=True)
class ConversationDecision:
    kind: str
    original: ConversationMessage
    delegation: Delegation | None = None

    @property
    def structured_output(self) -> dict[str, Any] | None:
        return self.original.structured_output


class ConversationIntakeService:
    """Recover registration/classification independently, then commit delegation atomically."""

    def __init__(self, store: ConversationIntakeStore, classifier: ConversationClassifier, route: str) -> None:
        self.store = store
        self.classifier = classifier
        self.route = route

    async def admit(
        self,
        *,
        host_id: str,
        actor_id: str,
        session_id: str,
        project_id: str,
        message_id: str,
        content: str,
        materials: list[dict[str, Any]],
    ) -> ConversationDecision:
        self.store.configure_route(self.route, host_id=host_id, session_id=session_id)
        original = self.store.register(
            host_id=host_id, actor_id=actor_id, session_id=session_id, project_id=project_id,
            message_id=message_id, content=content, materials=materials,
        )
        if original.classification is None:
            result = await self.classifier.classify(original.content, original.materials)
            original = self.store.classify(message_id, result.kind, result.structured_output)
        if original.classification == "DELEGATE" and original.command_id is None:
            if project_id == "__unscoped__":
                raise ValueError("A project is required for professional delegation")
            delegation = self.store.delegate(message_id, route=self.route)
        elif original.command_id is not None:
            command = self.store.commands.read_scoped(
                self.store.commands.path, host_id=host_id, actor_id=actor_id, session_id=session_id,
                message_id=original.command_id,
            )
            if command is None:
                raise ValueError("Original delegation is unavailable")
            ownership = self.store.commands.route_of(self.store.commands.path, command.message_id)
            if ownership is None:
                raise ValueError("Original delegation has no route")
            delegation = Delegation(command, *ownership, replay=True)
        else:
            delegation = None
        return ConversationDecision(original.classification or "ASK", original, delegation)
