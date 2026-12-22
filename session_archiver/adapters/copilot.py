"""VS Code Copilot Chat: <Code User dir>/workspaceStorage/<hash>/chatSessions/<id>.json|.jsonl

.json  : the whole session object.
.jsonl : a mutation log. kind 0 = initial object, 1 = set value at path `k`,
         2 = truncate array at `k` to `i` (if given) then append `v`, 3 = delete `k`.
The same session can exist in both forms; the .jsonl one is newer and wins.
"""
from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

from ..model import Message, ToolCall
from ..util import iso_from_ms
from .base import Adapter, BackupItem, Unit, as_text, compact_json, jsonl


def replay(path: Path) -> dict:
    root: dict = {}
    for r in jsonl(path):
        kind, keys = r.get("kind"), r.get("k") or []
        if kind == 0:
            root = r.get("v") or {}
            continue
        if not keys:
            continue
        try:
            cur = root
            for k in keys[:-1]:
                cur = cur[k]
            last = keys[-1]
            if kind == 1:
                if isinstance(cur, list) and last == len(cur):
                    cur.append(r.get("v"))
                else:
                    cur[last] = r.get("v")
            elif kind == 2:
                arr = cur.get(last) if isinstance(cur, dict) else cur[last]
                if arr is None:
                    arr = cur[last] = []
                if r.get("i") is not None:
                    del arr[r["i"]:]
                arr.extend(r.get("v") or [])
            elif kind == 3:
                del cur[last]
        except (KeyError, IndexError, TypeError):
            continue  # tolerate a damaged row; later rows may still apply
    return root


def _md(v) -> str:
    return v if isinstance(v, str) else (v.get("value") or "") if isinstance(v, dict) else ""


class CopilotAdapter(Adapter):
    tool = "copilot"

    def _files(self) -> dict[str, list[Path]]:
        """session id -> files, preferred file first."""
        out: dict[str, list[Path]] = {}
        for pat in ("workspaceStorage/*/chatSessions/*", "globalStorage/emptyWindowChatSessions/*"):
            for f in sorted(self.root.glob(pat)):
                if f.suffix in (".json", ".jsonl"):
                    out.setdefault(f.stem, []).append(f)
        for fs in out.values():
            fs.sort(key=lambda f: (f.suffix != ".jsonl", -f.stat().st_mtime))
        return out

    def units(self):
        return [Unit(sid, fs, (lambda sid=sid, fs=fs: self.parse(sid, fs))) for sid, fs in self._files().items()]

    def backup_items(self):
        for sid, fs in self._files().items():
            for f in fs:
                yield BackupItem(f, str(f.relative_to(self.root)), gids=(f"copilot:{sid}",))

    @staticmethod
    def _folder(f: Path) -> str:
        try:
            w = json.loads((f.parent.parent / "workspace.json").read_text())
        except (OSError, json.JSONDecodeError):
            return ""
        return urllib.parse.unquote(w.get("folder") or w.get("workspace") or "").removeprefix("file://")

    def parse(self, sid: str, files: list[Path]):
        d, src = {}, files[0]
        for f in files:
            try:
                d = replay(f) if f.suffix == ".jsonl" else json.loads(f.read_text(encoding="utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if d.get("requests"):
                src = f
                break
        if not d.get("requests"):
            return []  # opened but never used
        s = self.new_session(sid)
        s.title = d.get("customTitle") or ""
        s.cwd = self._folder(src)
        s.started_at = iso_from_ms(d.get("creationDate"))
        s.ended_at = iso_from_ms(d.get("lastMessageDate")) or s.started_at
        for q in d["requests"]:
            if not isinstance(q, dict):
                continue
            ts = iso_from_ms(q.get("timestamp")) or s.started_at
            text = as_text(q.get("message"))
            if text:
                s.messages.append(Message(seq=0, role="user", ts=ts, text=text))
            a = Message(seq=0, role="assistant", ts=ts, model=(q.get("modelId") or "").split("/")[-1] or None)
            body = []
            for p in q.get("response") or []:
                if not isinstance(p, dict):
                    continue
                k = p.get("kind")
                if k is None or k == "markdownContent":
                    body.append(_md(p) or _md(p.get("content")))
                elif k == "thinking":
                    v = p.get("value")
                    a.thinking = (a.thinking + "\n" + (v if isinstance(v, str) else as_text(v))).strip()
                elif k == "toolInvocationSerialized":
                    a.tool_calls.append(ToolCall(p.get("toolId") or "?", compact_json(
                        {x: p[x] for x in ("invocationMessage", "pastTenseMessage", "toolSpecificData", "resultDetails")
                         if p.get(x)})))
                elif k == "inlineReference":
                    ref = p.get("inlineReference") or {}
                    body.append(p.get("name") or ref.get("name") or (ref.get("path") or "").rsplit("/", 1)[-1])
                elif k == "textEditGroup":
                    a.tool_calls.append(ToolCall("textEdit", compact_json(
                        {"path": (p.get("uri") or {}).get("path"), "edits": p.get("edits")})))
            a.text = "".join(body).strip()
            res = q.get("result") or {}
            timings = res.get("timings") or {}
            if isinstance(timings.get("totalElapsed"), (int, float)):
                a.latency_ms = int(timings["totalElapsed"])
            err = (res.get("errorDetails") or {}).get("message")
            if err:
                a.status, a.error = "error", str(err)[:300]
            if a.text or a.thinking or a.tool_calls or err:
                s.messages.append(a)
        s.finalize()
        return [s]
