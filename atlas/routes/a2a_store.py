"""Local A2A persistence adapter, independent of HTTP route handling."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from atlas.routes.a2a_routes import Peer


# ---------------------------------------------------------------------------
# Grants and context aliases
# ---------------------------------------------------------------------------


@dataclass
class A2AStore:
    """Which peer created which task, and each peer's context aliases.

    Persisted as JSON (mode 600) when ``path`` is set, so grants survive a
    restart; process-local otherwise.
    """

    path: Optional[str] = None
    tasks: dict[str, dict[str, str]] = field(default_factory=dict)
    contexts: dict[str, dict[str, str]] = field(default_factory=dict)
    messages: dict[str, str] = field(default_factory=dict)
    texts: dict[str, dict[str, str]] = field(default_factory=dict)
    push: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    loaded: bool = False

    @staticmethod
    def _key(*parts: str) -> str:
        return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()

    def _load(self) -> None:
        if self.loaded:
            return
        if self.path:
            try:
                with open(self.path, encoding="utf-8") as handle:
                    data = json.load(handle)
            except FileNotFoundError:
                self.loaded = True
                return
            if not isinstance(data, dict):
                raise ValueError("Invalid A2A state")
            fields = {}
            for key in ("tasks", "contexts", "messages", "texts", "push"):
                value = data.get(key, {})
                if not isinstance(value, dict):
                    raise ValueError("Invalid A2A state field: " + key)
                if any(not isinstance(entry, str if key == "messages" else dict)
                       for entry in value.values()):
                    raise ValueError("Invalid A2A state entry: " + key)
                fields[key] = value
            required = {
                "tasks": ("peer", "context"),
                "contexts": ("conversation_id", "latest_task"),
                "texts": ("message_id", "text"),
            }
            for key, names in required.items():
                if any(not all(isinstance(entry.get(name), str) for name in names)
                       for entry in fields[key].values()):
                    raise ValueError("Invalid A2A state record: " + key)
            if any(not isinstance(config, dict)
                   for configs in fields["push"].values() for config in configs.values()):
                raise ValueError("Invalid A2A push configuration")
            self.tasks = fields["tasks"]
            self.contexts = fields["contexts"]
            self.messages = fields["messages"]
            self.texts = fields["texts"]
            self.push = fields["push"]
        self.loaded = True

    def _save(self) -> None:
        if not self.loaded:
            raise RuntimeError("A2A state has not been loaded")
        if not self.path:
            return
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".a2a-state-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"tasks": self.tasks, "contexts": self.contexts,
                           "messages": self.messages, "texts": self.texts,
                           "push": self.push}, handle)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def task(self, peer: Peer, task_id: str) -> Optional[dict[str, str]]:
        self._load()
        grant = self.tasks.get(task_id)
        return grant if grant and grant.get("peer") == peer.name else None

    @staticmethod
    def scope(peer: Peer) -> str:
        return json.dumps([peer.name, peer.user.lower(), peer.workspace, peer.model,
                           peer.compliance_level, peer.allow_approval_pause],
                          separators=(",", ":"))

    def context(self, peer: Peer, alias: str) -> Optional[dict[str, str]]:
        self._load()
        return self.contexts.get(self._key(peer.name, alias))

    def message(self, peer: Peer, message_id: str) -> Optional[str]:
        self._load()
        return self.messages.get(self._key(peer.name, message_id))

    def push_configs(self, task_id: str) -> dict[str, dict[str, Any]]:
        self._load()
        return dict(self.push.get(task_id) or {})

    def set_push(self, task_id: str, config_id: str, config: dict[str, Any]) -> None:
        self._load()
        self.push.setdefault(task_id, {})[config_id] = config
        self._save()

    def delete_push(self, task_id: str, config_id: str) -> bool:
        self._load()
        removed = self.push.get(task_id, {}).pop(config_id, None) is not None
        if not self.push.get(task_id, True):
            del self.push[task_id]
        if removed:
            self._save()
        return removed

    def meta(self, task_id: str) -> Optional[dict[str, str]]:
        """The peer's own message that started the task (kept for task history)."""
        self._load()
        return self.texts.get(task_id)

    def tasks_of(self, peer: Peer) -> list[tuple[str, dict[str, str]]]:
        """Tasks this peer created, newest first."""
        self._load()
        return [(tid, grant) for tid, grant in reversed(list(self.tasks.items()))
                if grant.get("peer") == peer.name]

    def record(self, peer: Peer, *, task_id: str, alias: str, conversation_id: str,
               message_id: str, text: str = "") -> None:
        self._load()
        if text:
            self.texts[task_id] = {"message_id": message_id, "text": text}
        self.tasks[task_id] = {"peer": peer.name, "context": alias}
        self.contexts[self._key(peer.name, alias)] = {
            "conversation_id": conversation_id, "latest_task": task_id,
            "scope": self.scope(peer)}
        self.messages[self._key(peer.name, message_id)] = task_id
        self._save()


_stores: dict[Optional[str], A2AStore] = {}


def get_store(path: Optional[str]) -> A2AStore:
    if path not in _stores:
        _stores[path] = A2AStore(path=path)
    return _stores[path]
