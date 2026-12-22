"""`telemetry-export`: strictly anonymized usage/quota telemetry.

Zero-text guarantee (enforced, not just intended):
  1. Output is *constructed* from an explicit field allowlist read from the
     index — message bodies, titles, cwd, source ids and paths are never selected.
  2. `validate()` walks the final object and rejects any key outside the
     allowlist and any string value that does not match a strict per-field
     pattern (ISO timestamp, sha256 hex, model id, enum). Export aborts on
     violation, so free text cannot leak even if a future change selects it.
"""
from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
from datetime import datetime, timezone

SCHEMA = "session-archiver.telemetry/1"

SESSION_FIELDS = ["machine", "profile", "tool", "session_hash", "started_at", "ended_at", "primary_model",
                  "models_used", "n_messages", "n_tool_calls", "tokens_in", "tokens_out", "tokens_cache_read",
                  "tokens_cache_write", "tokens_thinking", "latency_ms", "error_429_count", "error_count"]
STEP_FIELDS = ["t", "model", "tokens_in", "tokens_out", "tokens_cache_read", "tokens_cache_write",
               "tokens_thinking", "latency_ms", "n_tool_calls", "status", "is_429"]
TOP_FIELDS = ["schema", "generated_at", "filters", "n_sessions", "sessions", "unattributed_429_events"]
FILTER_FIELDS = ["tool", "machine", "since"]

RX = {
    "ts": re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"),
    "date": re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?$"),
    "hash": re.compile(r"^[0-9a-f]{64}$"),
    "model": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,79}$"),
    "ident": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$"),
    "tool": re.compile(r"^(claude|codex|antigravity|cursor-cli|cursor-ide|copilot|claude-desktop|claude-history)$"),
    "status": re.compile(r"^(ok|error|rate_limited)$"),
    "schema": re.compile(r"^" + re.escape(SCHEMA) + r"$"),
}
FIELD_RX = {
    "machine": "ident", "profile": "ident", "tool": "tool", "session_hash": "hash", "started_at": "ts",
    "ended_at": "ts", "primary_model": "model", "models_used": "model", "t": "ts", "model": "model",
    "status": "status", "schema": "schema", "generated_at": "ts", "since": "date",
    "unattributed_429_events": "ts",
}
TOOL_ALIASES = {"agy": ["antigravity"], "antigravity": ["antigravity"], "claude": ["claude"],
                "claude-code": ["claude"], "codex": ["codex"], "cursor": ["cursor-cli", "cursor-ide"],
                "cursor-cli": ["cursor-cli"], "cursor-ide": ["cursor-ide"],
                "copilot": ["copilot"], "claude-desktop": ["claude-desktop"], "claude-history": ["claude-history"]}


class TelemetryViolation(ValueError):
    pass


def resolve_tools(tool: str | None) -> list[str] | None:
    if not tool:
        return None
    out = []
    for t in tool.split(","):
        t = t.strip().lower()
        if t not in TOOL_ALIASES:
            raise ValueError(f"unknown tool {t!r}; choose from {sorted(TOOL_ALIASES)}")
        out += TOOL_ALIASES[t]
    return out


def _check_str(key: str, v: str) -> None:
    kind = FIELD_RX.get(key)
    if kind is None or not RX[kind].match(v):
        raise TelemetryViolation(f"disallowed string value for {key!r}: {v[:40]!r}")


def validate(obj) -> None:
    def walk(o, key: str, allowed: list[str] | None):
        if isinstance(o, dict):
            for k, v in o.items():
                if allowed is not None and k not in allowed:
                    raise TelemetryViolation(f"disallowed key {k!r}")
                if k == "sessions":
                    walk(v, k, SESSION_FIELDS + ["steps"])
                elif k == "steps":
                    walk(v, k, STEP_FIELDS)
                elif k == "filters":
                    walk(v, k, FILTER_FIELDS)
                else:
                    walk(v, k, None)
        elif isinstance(o, list):
            for x in o:
                if isinstance(x, dict):
                    walk(x, key, allowed)
                else:
                    walk(x, key, None)
        elif isinstance(o, str):
            _check_str(key, o)
        elif o is None or isinstance(o, (bool, int, float)):
            return
        else:
            raise TelemetryViolation(f"bad type for {key}: {type(o)}")

    walk(obj, "", TOP_FIELDS)


def build(con: sqlite3.Connection, tool: str | None = None, machine: str | None = None,
          since: str | None = None, steps: bool = True, unattributed_429: list[str] | None = None) -> dict:
    tools = resolve_tools(tool)
    where, params = [], []
    if tools:
        where.append("tool IN (%s)" % ",".join("?" * len(tools)))
        params += tools
    if machine:
        where.append("machine = ?")
        params.append(machine)
    if since:
        if not RX["date"].match(since):
            raise ValueError("--since must be YYYY-MM-DD")
        where.append("COALESCE(ended_at, started_at) >= ?")
        params.append(since)
    sql = ("SELECT gid, machine, profile, tool, session_hash, started_at, ended_at, primary_model, models_used, "
           "n_messages, n_tool_calls, tokens_in, tokens_out, tokens_cache_read, tokens_cache_write, tokens_thinking, "
           "latency_ms, error_429_count, error_count FROM sessions"
           + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY started_at, session_hash")
    sessions = []
    for row in con.execute(sql, params).fetchall():
        gid = row[0]
        d = dict(zip(SESSION_FIELDS, row[1:]))
        d["models_used"] = json.loads(d["models_used"] or "[]")
        if steps:
            st = []
            for r in con.execute(
                    "SELECT ts, model, tokens_in, tokens_out, tokens_cache_read, tokens_cache_write, tokens_thinking, "
                    "latency_ms, n_tool_calls, status FROM messages WHERE gid=? AND "
                    "(role='assistant' OR status!='ok' OR tokens_in IS NOT NULL) ORDER BY seq", (gid,)):
                sd = dict(zip(STEP_FIELDS[:-1], r))
                sd["is_429"] = sd["status"] == "rate_limited"
                st.append(sd)
            d["steps"] = st
        sessions.append(d)
    out = {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "filters": {k: v for k, v in (("tool", tools), ("machine", machine), ("since", since)) if v},
        "n_sessions": len(sessions),
        "sessions": sessions,
    }
    if unattributed_429 is not None and (not tools or "antigravity" in tools):
        out["unattributed_429_events"] = [e for e in unattributed_429 if not since or e >= since]
    validate(out)  # raises TelemetryViolation -> nothing is written
    return out


def to_csv(obj: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(SESSION_FIELDS)
    for s in obj["sessions"]:
        w.writerow([";".join(s[k]) if k == "models_used" else ("" if s[k] is None else s[k]) for k in SESSION_FIELDS])
    return buf.getvalue()
