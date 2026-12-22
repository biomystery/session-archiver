"""Claude Code: ~/.claude/projects/<slug>/<session>.jsonl (+ <session>/subagents/*.jsonl).

Assistant turns are streamed as one JSONL row per content block sharing the same
`message.id`; rows are merged and usage is counted once per message id.
"""
from __future__ import annotations

from pathlib import Path

from ..model import Message, ToolCall
from ..util import norm_ts, ts_ms_precise
from .base import Adapter, BackupItem, Unit, as_text, compact_json, jsonl


class ClaudeAdapter(Adapter):
    tool = "claude"

    @property
    def projects(self) -> Path:
        return self.root / "projects"

    def _files(self) -> list[Path]:
        if not self.projects.exists():
            return []
        return sorted(self.projects.glob("*/*.jsonl")) + sorted(self.projects.glob("*/*/subagents/*.jsonl"))

    def units(self) -> list[Unit]:
        out = []
        for f in self._files():
            if f.parent.name == "subagents":
                sid = f"{f.parent.parent.name}/{f.stem}"
                parent = f.parent.parent.name
            else:
                sid, parent = f.stem, None
            out.append(Unit(sid, [f], (lambda f=f, sid=sid, parent=parent: [self.parse(f, sid, parent)])))
        return out

    def backup_items(self):
        for f in self._files():
            sid = f"{f.parent.parent.name}/{f.stem}" if f.parent.name == "subagents" else f.stem
            yield BackupItem(f, "projects/" + str(f.relative_to(self.projects)), gids=(f"claude:{sid}",))

    # ------------------------------------------------------------------
    def parse(self, path: Path, sid: str, parent: str | None):
        s = self.new_session(sid)
        s.parent_id = f"{self.tool}:{parent}" if parent else None
        msgs: list[Message] = []
        by_id: dict[str, Message] = {}
        last_ts_precise: int | None = None
        tool_names: dict[str, str] = {}
        for r in jsonl(path):
            t = r.get("type")
            if not s.cwd and r.get("cwd"):
                s.cwd = r["cwd"]
            if t == "ai-title" and r.get("aiTitle"):
                s.title = r["aiTitle"]
            elif t == "custom-title" and r.get("customTitle"):
                s.title = r["customTitle"]
            if t not in ("user", "assistant"):
                continue
            m = r.get("message") or {}
            ts = norm_ts(r.get("timestamp"))
            tsp = ts_ms_precise(r.get("timestamp"))
            content = m.get("content")
            if t == "assistant":
                mid = m.get("id") or r.get("uuid")
                cur = by_id.get(mid)
                if cur is None:
                    cur = Message(seq=0, role="assistant", ts=ts, model=m.get("model"))
                    if cur.model == "<synthetic>":
                        cur.model = None
                    u = m.get("usage") or {}
                    if u:
                        cur.tokens_in = u.get("input_tokens")
                        cur.tokens_out = u.get("output_tokens")
                        cur.tokens_cache_read = u.get("cache_read_input_tokens")
                        cur.tokens_cache_write = u.get("cache_creation_input_tokens")
                        det = u.get("output_tokens_details") or {}
                        cur.tokens_thinking = det.get("thinking_tokens")
                    if r.get("isApiErrorMessage"):
                        cur.status = "rate_limited" if r.get("apiErrorStatus") == 429 else "error"
                        cur.error = (as_text(content) or str(r.get("error") or ""))[:300]
                        cur.tokens_in = cur.tokens_out = cur.tokens_cache_read = cur.tokens_cache_write = None
                    if last_ts_precise and tsp and not r.get("isApiErrorMessage"):
                        cur.latency_ms = max(0, tsp - last_ts_precise)
                    by_id[mid] = cur
                    msgs.append(cur)
                for b in content if isinstance(content, list) else [{"type": "text", "text": as_text(content)}]:
                    bt = b.get("type")
                    if bt == "text" and b.get("text"):
                        cur.text = (cur.text + "\n\n" + b["text"]).strip()
                    elif bt == "thinking" and b.get("thinking"):
                        cur.thinking = (cur.thinking + "\n\n" + b["thinking"]).strip()
                    elif bt in ("tool_use", "server_tool_use"):
                        cur.tool_calls.append(ToolCall(b.get("name", "?"), compact_json(b.get("input"))))
                        tool_names[b.get("id", "")] = b.get("name", "?")
                continue
            # ---- user rows: real prompts, tool results, meta injections
            last_ts_precise = tsp or last_ts_precise
            if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_result":
                        continue
                    tm = Message(seq=0, role="tool", ts=ts, text=as_text(b.get("content")),
                                 tool_name=tool_names.get(b.get("tool_use_id", "")))
                    if b.get("is_error"):
                        tm.status = "error"
                    msgs.append(tm)
                continue
            text = as_text(content)
            if not text.strip():
                continue
            role = "system" if (r.get("isMeta") or r.get("isCompactSummary") or r.get("isVisibleInTranscriptOnly")) else "user"
            msgs.append(Message(seq=0, role=role, ts=ts, text=text))
        s.messages = msgs
        s.finalize()
        return s
