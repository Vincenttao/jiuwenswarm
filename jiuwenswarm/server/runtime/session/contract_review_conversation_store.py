"""Durable conversational intake and per-source-session HUB/LEGACY ownership."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contract_review_commands import ContractReviewCommand, ContractReviewCommandStore, RouteConflict


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _material_identity(material: dict[str, Any]) -> dict[str, Any]:
    material_id = material.get("materialId", material.get("contentId"))
    if not isinstance(material_id, str) or not material_id:
        raise ValueError("A stable materialId/contentId is required")
    version = material.get("version", 1)
    if type(version) is not int or version < 1:
        raise ValueError("Material version must be a positive integer")
    return {"materialId": material_id, "version": version, "role": material["role"]}


def conversation_digest(content: str, materials: list[dict[str, Any]]) -> str:
    """Match HubA2aService.createDigest, including JSON member order."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    canonical = {
        "instruction": normalized,
        "materials": [_material_identity(material) for material in materials],
    }
    encoded = json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class ConversationMessage:
    message_id: str
    host_id: str
    actor_id: str
    session_id: str
    project_id: str
    content: str
    materials: list[dict[str, Any]]
    input_digest: str
    classification: str | None
    structured_output: dict[str, Any] | None
    command_id: str | None
    route: str
    route_epoch: int


@dataclass(frozen=True, slots=True)
class Delegation:
    command: ContractReviewCommand
    route: str
    route_epoch: int
    replay: bool


class ConversationIntakeStore:
    """Persist the original message before classification and freeze its first decision."""

    def __init__(self, path: Path) -> None:
        self.commands = ContractReviewCommandStore(path)
        with self.commands._transaction() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS contract_review_conversation_messages (
                    message_id TEXT PRIMARY KEY,
                    host_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    materials TEXT NOT NULL,
                    input_digest TEXT NOT NULL,
                    classification TEXT CHECK (classification IN ('ASK', 'CLARIFY', 'DELEGATE')),
                    structured_output TEXT,
                    command_id TEXT REFERENCES contract_review_commands(message_id),
                    route TEXT NOT NULL DEFAULT 'LEGACY' CHECK (route IN ('HUB', 'LEGACY')),
                    route_epoch INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (host_id, actor_id, session_id, message_id)
                )
            """)
            columns = {row["name"] for row in conn.execute(
                "PRAGMA table_info(contract_review_conversation_messages)",
            )}
            if "route" not in columns:
                conn.execute("ALTER TABLE contract_review_conversation_messages ADD COLUMN route TEXT NOT NULL DEFAULT 'LEGACY'")
                conn.execute("ALTER TABLE contract_review_conversation_messages ADD COLUMN route_epoch INTEGER NOT NULL DEFAULT 0")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS contract_review_route_epoch (
                    host_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    route TEXT NOT NULL CHECK (route IN ('HUB', 'LEGACY')),
                    epoch INTEGER NOT NULL CHECK (epoch >= 1),
                    PRIMARY KEY (host_id, session_id)
                )
            """)
            # Remove the abandoned global singleton table without discarding its name/data accidentally.
            row = conn.execute("PRAGMA table_info(contract_review_route_epoch)").fetchall()
            if any(column["name"] == "singleton" for column in row):
                conn.execute("ALTER TABLE contract_review_route_epoch RENAME TO contract_review_route_epoch_global_obsolete")
                conn.execute("""
                    CREATE TABLE contract_review_route_epoch (
                        host_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        route TEXT NOT NULL CHECK (route IN ('HUB', 'LEGACY')),
                        epoch INTEGER NOT NULL CHECK (epoch >= 1),
                        PRIMARY KEY (host_id, session_id)
                    )
                """)

    @staticmethod
    def _read(conn: Any, message_id: str) -> ConversationMessage:
        row = conn.execute(
            "SELECT * FROM contract_review_conversation_messages WHERE message_id = ?", (message_id,),
        ).fetchone()
        if row is None:
            raise KeyError(message_id)
        return ConversationMessage(
            message_id=row["message_id"], host_id=row["host_id"], actor_id=row["actor_id"],
            session_id=row["session_id"], project_id=row["project_id"], content=row["content"],
            materials=json.loads(row["materials"]), input_digest=row["input_digest"],
            classification=row["classification"],
            structured_output=json.loads(row["structured_output"]) if row["structured_output"] else None,
            command_id=row["command_id"], route=row["route"], route_epoch=int(row["route_epoch"]),
        )

    @staticmethod
    def _route(conn: Any, host_id: str, session_id: str) -> tuple[str, int]:
        row = conn.execute(
            "SELECT route, epoch FROM contract_review_route_epoch WHERE host_id = ? AND session_id = ?",
            (host_id, session_id),
        ).fetchone()
        return (str(row["route"]), int(row["epoch"])) if row is not None else ("LEGACY", 0)

    def register(
        self, *, host_id: str, actor_id: str, session_id: str, project_id: str,
        message_id: str, content: str, materials: list[dict[str, Any]],
    ) -> ConversationMessage:
        scope = (message_id, host_id, actor_id, session_id, project_id)
        if not all(isinstance(value, str) and value.strip() for value in scope):
            raise ValueError("Original message and source scope are required")
        normalized = [_material_identity(material) for material in materials]
        digest = conversation_digest(content, normalized)
        with self.commands._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM contract_review_conversation_messages WHERE message_id = ?", (message_id,),
            ).fetchone()
            if row is not None:
                bound = (row["message_id"], row["host_id"], row["actor_id"], row["session_id"], row["project_id"])
                if bound != scope or row["input_digest"] != digest:
                    raise ValueError("Original message key already binds different input")
                return self._read(conn, message_id)
            route, epoch = self._route(conn, host_id, session_id)
            conn.execute("""
                INSERT INTO contract_review_conversation_messages (
                    message_id, host_id, actor_id, session_id, project_id,
                    content, materials, input_digest, route, route_epoch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (*scope, content, canonical_json(normalized), digest, route, epoch))
            return self._read(conn, message_id)

    def read(self, message_id: str) -> ConversationMessage | None:
        with self.commands._transaction() as conn:
            row = conn.execute(
                "SELECT 1 FROM contract_review_conversation_messages WHERE message_id = ?", (message_id,),
            ).fetchone()
            return self._read(conn, message_id) if row is not None else None

    def configure_route(self, route: str, *, host_id: str, session_id: str) -> int:
        if route not in ("HUB", "LEGACY"):
            raise ValueError("Unsupported review route")
        with self.commands._transaction() as conn:
            current_route, epoch = self._route(conn, host_id, session_id)
            if current_route == route and epoch:
                return epoch
            next_epoch = epoch + 1
            conn.execute("""
                INSERT INTO contract_review_route_epoch(host_id, session_id, route, epoch) VALUES (?, ?, ?, ?)
                ON CONFLICT(host_id, session_id) DO UPDATE SET route = excluded.route, epoch = excluded.epoch
            """, (host_id, session_id, route, next_epoch))
            return next_epoch

    def classify(self, message_id: str, kind: str, structured_output: dict[str, Any] | None = None) -> ConversationMessage:
        if kind not in ("ASK", "CLARIFY", "DELEGATE"):
            raise ValueError("Unsupported conversational classification")
        with self.commands._transaction() as conn:
            current = self._read(conn, message_id)
            if current.classification is not None:
                return current
            output_json = canonical_json(structured_output) if structured_output is not None else None
            conn.execute(
                "UPDATE contract_review_conversation_messages SET classification = ?, structured_output = ? "
                "WHERE message_id = ? AND classification IS NULL", (kind, output_json, message_id),
            )
            return self._read(conn, message_id)

    def delegate(self, message_id: str, *, route: str = "HUB") -> Delegation:
        """Bind K and command, or recover solely from the command's durable owner."""
        with self.commands._transaction() as conn:
            current = self._read(conn, message_id)
            if current.classification != "DELEGATE":
                raise ValueError("Only a delegated conversation can create a review command")
            if current.command_id is not None:
                row = conn.execute(
                    "SELECT * FROM contract_review_commands WHERE message_id = ?", (current.command_id,),
                ).fetchone()
                owner = conn.execute(
                    "SELECT route, route_epoch FROM contract_review_routes WHERE message_id = ?",
                    (current.command_id,),
                ).fetchone()
                if row is None or owner is None:
                    raise RouteConflict("Conversation command has no durable owner")
                from .contract_review_commands import _record
                return Delegation(_record(row), str(owner["route"]), int(owner["route_epoch"]), True)
            current_route, epoch = self._route(conn, current.host_id, current.session_id)
            if current_route != route or epoch != current.route_epoch:
                raise RouteConflict("The session route epoch changed before delegation")
            command = self.commands._submit_in_transaction(
                conn, current.host_id, current.actor_id, current.session_id, current.message_id, "intake",
                {
                    "instruction": current.content, "materials": current.materials,
                    "digest": current.input_digest, "contractId": current.materials[0]["materialId"],
                    "bodyVersion": "V" + str(current.materials[0]["version"]),
                },
                {"project": current.project_id, "routeEpoch": {
                    "projectId": current.project_id, "epoch": epoch,
                }},
                route=route, route_epoch=epoch,
            )
            conn.execute(
                "UPDATE contract_review_conversation_messages SET command_id = ? WHERE message_id = ?",
                (command.message_id, message_id),
            )
            return Delegation(command, route, epoch, False)
