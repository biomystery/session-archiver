"""Tier 2: deterministic, redacted Markdown (one file per session) + manifest.jsonl.

Determinism: output depends only on the (already redacted) Session; no
wall-clock values, stable ordering, stable caps -> re-sync rewrites nothing.
"""
from __future__ import annotations

import json
import re
import unicodedata

from .model import Message, Session

TOOL_INPUT_CAP = 600
TOOL_RESULT_CAP = 1500
SYSTEM_CAP = 1500
TEXT_CAP = 60000  # per user/assistant message
FILE_SOFT_CAP = 4_500_000


def slugify(title: str, maxlen: int = 48) -> str:
    t = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode()
    t = re.sub(r"[^A-Za-z0-9]+", "-", t).strip("-").lower()
    return t[:maxlen].strip("-") or "session"


def md_relpath(s: Session) -> str:
    date = (s.started_at or "0000-00-00")[:10]
    y, m = date[:4], date[5:7]
    last = re.sub(r"^agent-", "", s.source_id.split("/")[-1])
    sid = re.sub(r"[^A-Za-z0-9]", "", last)[:8] or "x"
    return f"sessions/{s.machine}/{s.tool}/{y}/{m}/{date}-{slugify(s.title)}-{sid}.md"


def _fence(text: str, lang: str = "") -> str:
    longest = max((len(x) for x in re.findall(r"`+", text)), default=0)
    f = "`" * max(3, longest + 1)
    return f"{f}{lang}\n{text}\n{f}"


def _cap(text: str, n: int) -> str:
    if len(text) <= n:
        return text
    return text[:n] + f"\n… [truncated {len(text) - n:,} chars]"


def _yaml(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(v, ensure_ascii=False)  # JSON scalars/arrays are valid YAML


def _when(ts: str | None) -> str:
    return ts.replace("T", " ").replace("Z", " UTC") if ts else ""


def _details(summary: str, body: str) -> str:
    return f"<details><summary>{summary}</summary>\n\n{body}\n\n</details>"


def _esc_summary(s: str) -> str:
    return s.replace("<", "&lt;").replace(">", "&gt;")


def render_message(m: Message, thinking_cap: int, text_cap: int) -> str:
    out = []
    meta = " · ".join(x for x in (_when(m.ts), f"`{m.model}`" if m.model else "",
                                  "⚠️ rate-limited (429)" if m.status == "rate_limited" else
                                  ("⚠️ error" if m.status == "error" else "")) if x)
    if m.role == "user":
        out.append(f"### 👤 User{' · ' + meta if meta else ''}\n")
        out.append(_cap(m.text, text_cap))
    elif m.role == "assistant":
        out.append(f"### 🤖 Assistant{' · ' + meta if meta else ''}\n")
        if m.thinking:
            out.append(_details("Thinking", _cap(m.thinking, thinking_cap)))
        if m.text:
            out.append(_cap(m.text, text_cap))
        if m.error:
            out.append(f"> error: {_cap(m.error, 300)}")
        if m.tool_calls:
            names = ", ".join(dict.fromkeys(tc.name for tc in m.tool_calls))
            body = "\n\n".join(f"**{tc.name}**\n\n" + _fence(_cap(tc.input, TOOL_INPUT_CAP), "json") for tc in m.tool_calls)
            out.append(_details(_esc_summary(f"Tool calls ({len(m.tool_calls)}): {names}"), body))
    elif m.role == "tool":
        label = f"Result: {m.tool_name}" if m.tool_name else "Tool result"
        if m.status != "ok":
            label += " ⚠️"
        out.append(_details(_esc_summary(f"{label} ({len(m.text):,} chars)"), _fence(_cap(m.text, TOOL_RESULT_CAP), "text")))
    else:
        if not (m.text or m.error):
            return ""
        label = "System" + (" ⚠️ " + m.status if m.status != "ok" else "")
        out.append(_details(label, _fence(_cap(m.text or m.error or "", SYSTEM_CAP), "text")))
    return "\n\n".join(x for x in out if x)


def render(s: Session, thinking_cap: int = 4000) -> str:
    h = s.header()
    front_keys = ["gid", "tool", "machine", "profile", "title", "started_at", "ended_at", "cwd", "parent_id",
                  "primary_model", "models_used", "n_messages", "n_tool_calls", "tokens_in", "tokens_out",
                  "tokens_cache_read", "tokens_cache_write", "tokens_thinking", "error_429_count", "partial"]
    fm = "\n".join(f"{k}: {_yaml(h.get(k))}" for k in front_keys)
    for text_cap in (TEXT_CAP, 20000, 5000):
        body = [f"---\n{fm}\n---\n", f"# {s.title or s.source_id}\n",
                f"*{s.tool} · {s.machine} · {_when(s.started_at)} → {_when(s.ended_at)} · "
                f"{h['n_messages']} messages · {h['n_tool_calls']} tool calls"
                + (f" · models: {', '.join(h['models_used'])}" if h["models_used"] else "") + "*\n"]
        if s.partial:
            body.append("> Reconstructed from a lossy fallback source (missing timestamps/models or partial text).\n")
        for m in s.messages:
            r = render_message(m, thinking_cap, text_cap)
            if r:
                body.append(r + "\n")
        out = "\n".join(body).rstrip() + "\n"
        if len(out.encode()) <= FILE_SOFT_CAP:
            return out
    return out


def manifest_row(s: Session, path: str, content_hash: str) -> dict:
    h = s.header()
    return {
        "gid": s.gid, "session_hash": s.session_hash, "tool": s.tool, "machine": s.machine, "profile": s.profile,
        "title": s.title, "started_at": s.started_at, "ended_at": s.ended_at,
        "primary_model": h["primary_model"], "models_used": h["models_used"],
        "n_messages": h["n_messages"], "n_tool_calls": h["n_tool_calls"],
        "tokens_in": h["tokens_in"], "tokens_out": h["tokens_out"],
        "error_429_count": h["error_429_count"], "path": path, "content_hash": content_hash,
    }
