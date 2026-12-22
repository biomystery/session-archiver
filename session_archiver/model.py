"""Canonical in-memory model shared by all adapters.

Every adapter yields `Session` objects made of `Message`s. Everything downstream
(redaction, norm/*.jsonl.gz, SQLite index, Markdown, telemetry) consumes only
this model, so adding a tool means writing one adapter.
"""
from __future__ import annotations

import hashlib
import json
import statistics
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any

SCHEMA_VERSION = 1

ROLES = ("user", "assistant", "tool", "system")


@dataclass
class ToolCall:
    name: str
    input: str = ""  # serialized arguments (redacted downstream)


@dataclass
class Message:
    seq: int
    role: str  # user | assistant | tool | system
    text: str = ""
    thinking: str = ""
    ts: str | None = None  # ISO-8601 UTC "YYYY-MM-DDTHH:MM:SSZ"
    model: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_name: str | None = None  # for role == "tool": which tool produced this result
    tokens_in: int | None = None
    tokens_out: int | None = None
    tokens_cache_read: int | None = None
    tokens_cache_write: int | None = None
    tokens_thinking: int | None = None
    latency_ms: int | None = None
    status: str = "ok"  # ok | error | rate_limited
    error: str | None = None  # short error text (redacted downstream; never exported as telemetry)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return {k: v for k, v in d.items()
                if k in ("seq", "role") or (v not in (None, "", []) and (k, v) != ("status", "ok"))}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Message":
        d = dict(d)
        d["tool_calls"] = [ToolCall(**tc) for tc in d.get("tool_calls", [])]
        d.setdefault("status", "ok")
        return cls(**d)


@dataclass
class Session:
    tool: str  # claude | codex | antigravity | cursor-cli | cursor-ide | copilot | claude-desktop | claude-history
    source_id: str
    machine: str = ""
    profile: str = ""
    title: str = ""
    cwd: str = ""
    started_at: str | None = None
    ended_at: str | None = None
    parent_id: str | None = None
    session_model: str | None = None  # session-level model hint (e.g. Cursor CLI meta.lastUsedModel)
    messages: list[Message] = field(default_factory=list)
    extra_429: int = 0  # rate-limit events attributed from logs (not tied to a step)
    extra_errors: int = 0
    partial: bool = False  # True when reconstructed from a lossy fallback source

    @property
    def gid(self) -> str:
        return f"{self.tool}:{self.source_id}"

    @property
    def session_hash(self) -> str:
        return hashlib.sha256(self.gid.encode()).hexdigest()

    # ---- derived metrics -------------------------------------------------
    def models_used(self) -> list[str]:
        seen: list[str] = []
        for m in self.messages:
            if m.model and m.model not in seen and not m.model.startswith("<"):
                seen.append(m.model)
        if not seen and self.session_model:
            seen.append(self.session_model)
        return seen

    def primary_model(self) -> str | None:
        c = Counter(m.model for m in self.messages if m.model and not m.model.startswith("<"))
        if c:
            # most assistant steps; ties broken by first appearance (stable)
            order = self.models_used()
            return max(order, key=lambda x: (c.get(x, 0), -order.index(x)))
        return self.session_model

    def metrics(self) -> dict[str, Any]:
        def s(attr: str) -> int | None:
            vals = [getattr(m, attr) for m in self.messages if getattr(m, attr) is not None]
            return sum(vals) if vals else None

        lat = [m.latency_ms for m in self.messages if m.latency_ms is not None]
        n429 = sum(1 for m in self.messages if m.status == "rate_limited") + self.extra_429
        nerr = sum(1 for m in self.messages if m.status in ("error", "rate_limited")) + self.extra_errors + self.extra_429
        return {
            "n_messages": sum(1 for m in self.messages if m.role in ("user", "assistant")),
            "n_user": sum(1 for m in self.messages if m.role == "user"),
            "n_assistant": sum(1 for m in self.messages if m.role == "assistant"),
            "n_tool_calls": sum(len(m.tool_calls) for m in self.messages),
            "tokens_in": s("tokens_in"),
            "tokens_out": s("tokens_out"),
            "tokens_cache_read": s("tokens_cache_read"),
            "tokens_cache_write": s("tokens_cache_write"),
            "tokens_thinking": s("tokens_thinking"),
            "latency_ms": int(statistics.median(lat)) if lat else None,
            "error_429_count": n429,
            "error_count": nerr,
        }

    def header(self) -> dict[str, Any]:
        h = {
            "schema": SCHEMA_VERSION,
            "gid": self.gid,
            "tool": self.tool,
            "source_id": self.source_id,
            "machine": self.machine,
            "profile": self.profile,
            "title": self.title,
            "cwd": self.cwd,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "parent_id": self.parent_id,
            "session_model": self.session_model,
            "primary_model": self.primary_model(),
            "models_used": self.models_used(),
            "extra_429": self.extra_429,
            "extra_errors": self.extra_errors,
            "partial": self.partial,
        }
        h.update(self.metrics())
        return h

    def to_records(self) -> list[dict[str, Any]]:
        return [{"type": "session", **self.header()}] + [
            {"type": "message", **m.to_dict()} for m in self.messages
        ]

    @classmethod
    def from_records(cls, recs: list[dict[str, Any]]) -> "Session":
        h = recs[0]
        s = cls(
            tool=h["tool"], source_id=h["source_id"], machine=h.get("machine", ""),
            profile=h.get("profile", ""), title=h.get("title", ""), cwd=h.get("cwd", ""),
            started_at=h.get("started_at"), ended_at=h.get("ended_at"),
            parent_id=h.get("parent_id"), session_model=h.get("session_model"),
            extra_429=h.get("extra_429", 0), extra_errors=h.get("extra_errors", 0),
            partial=h.get("partial", False),
        )
        for r in recs[1:]:
            r = {k: v for k, v in r.items() if k != "type"}
            s.messages.append(Message.from_dict(r))
        return s

    def content_hash(self) -> str:
        blob = json.dumps(self.to_records(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode()).hexdigest()

    def finalize(self) -> None:
        """Renumber seq, fill started/ended from message timestamps."""
        for i, m in enumerate(self.messages):
            m.seq = i
        ts = [m.ts for m in self.messages if m.ts]
        if ts:
            self.started_at = min(ts + ([self.started_at] if self.started_at else []))
            self.ended_at = max(ts + ([self.ended_at] if self.ended_at else []))
        if not self.title:
            for m in self.messages:
                if m.role == "user" and m.text.strip():
                    self.title = " ".join(m.text.split())[:80]
                    break
