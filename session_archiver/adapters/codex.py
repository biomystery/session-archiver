"""OpenAI Codex CLI: ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl."""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..model import Message, ToolCall
from ..util import norm_ts, ts_ms_precise
from .base import Adapter, BackupItem, Unit, as_text, compact_json, jsonl

UUID_RX = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")
TOOL_CALL_TYPES = {"function_call", "custom_tool_call", "local_shell_call", "web_search_call", "tool_search_call"}
TOOL_OUT_TYPES = {"function_call_output", "custom_tool_call_output", "local_shell_call_output", "tool_search_output"}


class CodexAdapter(Adapter):
    tool = "codex"

    def _files(self) -> list[Path]:
        d = self.root / "sessions"
        return sorted(d.glob("**/rollout-*.jsonl")) if d.exists() else []

    def _titles(self) -> dict[str, str]:
        p = self.root / "session_index.jsonl"
        out = {}
        if p.exists():
            for r in jsonl(p):
                if r.get("id") and r.get("thread_name"):
                    out[r["id"]] = r["thread_name"]
        return out

    def units(self):
        out = []
        titles_path = self.root / "session_index.jsonl"
        for f in self._files():
            m = UUID_RX.search(f.name)
            sid = m.group(1) if m else f.stem
            paths = [f] + ([titles_path] if titles_path.exists() else [])
            out.append(Unit(sid, paths, (lambda f=f, sid=sid: [self.parse(f, sid)])))
        return out

    def backup_items(self):
        for f in self._files():
            m = UUID_RX.search(f.name)
            yield BackupItem(f, str(f.relative_to(self.root)), gids=(f"codex:{m.group(1) if m else f.stem}",))
        for name in ("session_index.jsonl", "history.jsonl"):
            p = self.root / name
            if p.exists():
                yield BackupItem(p, name)

    def parse(self, path: Path, sid: str):
        s = self.new_session(sid)
        s.title = self._titles().get(sid, "")
        msgs: list[Message] = []
        model = None
        call_names: dict[str, str] = {}
        last_assistant: Message | None = None
        last_prompt_ms: int | None = None
        pending_calls: Message | None = None
        for r in jsonl(path):
            t, p = r.get("type"), r.get("payload") or {}
            ts = norm_ts(r.get("timestamp"))
            tsp = ts_ms_precise(r.get("timestamp"))
            if t == "session_meta":
                s.cwd = p.get("cwd") or s.cwd
                s.started_at = norm_ts(p.get("timestamp")) or s.started_at
                if (p.get("parent_thread_id") or p.get("forked_from_id")):
                    s.parent_id = f"codex:{p.get('parent_thread_id') or p.get('forked_from_id')}"
                continue
            if t == "turn_context":
                model = p.get("model") or model
                s.cwd = s.cwd or p.get("cwd", "")
                continue
            if t == "token_usage_record":
                u = p.get("usage") or {}
                tgt = last_assistant
                if tgt is None or tgt.tokens_in is not None:
                    # usage for a response that only produced tool calls / reasoning
                    tgt = Message(seq=0, role="assistant", ts=ts, model=p.get("model") or model)
                    if pending_calls is not None:
                        tgt = pending_calls
                    else:
                        msgs.append(tgt)
                tgt.model = p.get("model") or tgt.model or model
                tgt.tokens_in = u.get("input_tokens")
                tgt.tokens_cache_read = u.get("cached_input_tokens")
                tgt.tokens_cache_write = u.get("cache_write_input_tokens")
                tgt.tokens_out = u.get("output_tokens")
                tgt.tokens_thinking = u.get("reasoning_output_tokens")
                if last_prompt_ms and tsp:
                    tgt.latency_ms = max(0, tsp - last_prompt_ms)
                last_prompt_ms = tsp
                last_assistant = None
                pending_calls = None
                continue
            if t == "event_msg":
                et = p.get("type")
                if et in ("error", "stream_error"):
                    txt = str(p.get("message") or p.get("error") or "")
                    em = Message(seq=0, role="system", ts=ts, text="", error=txt[:300],
                                 status="rate_limited" if re.search(r"\b429\b|rate.?limit|usage limit", txt, re.I) else "error")
                    msgs.append(em)
                continue
            if t != "response_item":
                continue
            pt = p.get("type")
            if pt == "message":
                role = p.get("role")
                kinds = (p.get("internal_chat_message_metadata_passthrough") or {}).get("content_item_kinds") or []
                text = as_text(p.get("content"))
                if role == "developer" or (role == "user" and kinds and not any(k.startswith("user.") for k in kinds)):
                    continue  # harness / system prompts are not part of the conversation
                if role == "user":
                    msgs.append(Message(seq=0, role="user", ts=ts, text=text))
                    last_prompt_ms = tsp
                    pending_calls = None
                elif role == "assistant":
                    if pending_calls is not None and not pending_calls.text and pending_calls.tokens_in is None:
                        pending_calls.text = text
                        last_assistant = pending_calls
                    else:
                        last_assistant = Message(seq=0, role="assistant", ts=ts, text=text, model=model)
                        msgs.append(last_assistant)
            elif pt == "reasoning":
                summ = "\n".join(as_text(x) for x in (p.get("summary") or []))
                if summ:
                    tgt = pending_calls or last_assistant
                    if tgt is None:
                        tgt = Message(seq=0, role="assistant", ts=ts, model=model)
                        msgs.append(tgt)
                        pending_calls = tgt
                    tgt.thinking = (tgt.thinking + "\n" + summ).strip()
            elif pt in TOOL_CALL_TYPES:
                name = p.get("name") or pt.replace("_call", "")
                args = p.get("arguments") or p.get("input") or p.get("action") or ""
                call_names[p.get("call_id", "")] = name
                tgt = pending_calls or last_assistant
                if tgt is None or tgt.tokens_in is not None:
                    tgt = Message(seq=0, role="assistant", ts=ts, model=model)
                    msgs.append(tgt)
                pending_calls = tgt
                last_assistant = tgt
                tgt.tool_calls.append(ToolCall(name, compact_json(args)))
            elif pt in TOOL_OUT_TYPES:
                out = p.get("output")
                if isinstance(out, str):
                    try:
                        j = json.loads(out)
                        out = j.get("output", out) if isinstance(j, dict) else out
                    except json.JSONDecodeError:
                        pass
                msgs.append(Message(seq=0, role="tool", ts=ts, text=as_text(out),
                                    tool_name=call_names.get(p.get("call_id", ""))))
        s.messages = msgs
        s.finalize()
        return s
