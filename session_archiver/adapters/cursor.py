"""Cursor: CLI agent (`cursor-agent`) and IDE composer.

cursor-cli : ~/.cursor/chats/<workspace-hash>/<agent-id>/store.db
             blobs(id sha256, data) — JSON message blobs + protobuf tree nodes.
             meta['0'] is hex(JSON) with latestRootBlobId; the root protobuf's
             field 1 is the ordered list of message blob ids.
             (meta.blobEncryptionKey is never read into outputs.)
cursor-ide : <Cursor User dir>/globalStorage/state.vscdb cursorDiskKV
             composerData:<id> + bubbleId:<id>:<bubble>; plus IDE agent
             transcripts in ~/.cursor/projects/*/agent-transcripts/ whose id is
             neither a CLI chat nor a composer in state.vscdb.
             Raw backup exports ONLY composer/bubble rows (state.vscdb also holds
             auth tokens in ItemTable, so the file itself is never copied).
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..model import Message, ToolCall
from ..util import iso, iso_from_ms, norm_ts, pb_decode, sqlite_readonly, ProtoError
from .base import Adapter, BackupItem, Unit, as_text, compact_json, jsonl

RX_TS = re.compile(r"<timestamp>([^<]+)</timestamp>")
RX_QUERY = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.S)
RX_TS_PARSE = re.compile(r"(\w+ \d{1,2}, \d{4}), (\d{1,2}:\d{2} [AP]M) \(UTC([+-]\d{1,2})(?::?(\d{2}))?\)")


def parse_cursor_ts(s: str) -> str | None:
    """'Thursday, Nov 12, 2026, 3:52 PM (UTC-8)' -> '2026-11-12T23:52:00Z'"""
    m = RX_TS_PARSE.search(s or "")
    if not m:
        return None
    try:
        dt = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%b %d, %Y %I:%M %p")
    except ValueError:
        return None
    off = timedelta(hours=int(m.group(3)), minutes=(int(m.group(4) or 0) * (1 if int(m.group(3)) >= 0 else -1)))
    return iso(dt.replace(tzinfo=timezone(off)))


def clean_cursor_user(text: str) -> tuple[str, str | None, bool]:
    """-> (clean text, iso ts, is_injected_context)"""
    ts = None
    if (m := RX_TS.search(text)):
        ts = parse_cursor_ts(m.group(1))
    if (q := RX_QUERY.search(text)):
        return q.group(1), ts, False
    injected = text.lstrip().startswith(("<user_info>", "<conversation_summary>", "<system_reminder>", "<rules>", "<agent_skills>"))
    return text, ts, injected


def _blocks_to_message(role: str, content, model_hint: str | None) -> Message:
    m = Message(seq=0, role=role)
    if isinstance(content, str):
        m.text = content
        return m
    for b in content or []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            m.text = (m.text + "\n\n" + (b.get("text") or "")).strip()
        elif t == "reasoning":
            if b.get("text"):
                m.thinking = (m.thinking + "\n" + b["text"]).strip()
            mn = ((b.get("providerOptions") or {}).get("cursor") or {}).get("modelName")
            m.model = mn or m.model
        elif t == "tool-call":
            m.tool_calls.append(ToolCall(b.get("toolName", "?"), compact_json(b.get("args", b.get("input", "")))))
        elif t == "tool-result":
            m.tool_name = b.get("toolName")
            r = b.get("result")
            m.text = (m.text + "\n" + (r if isinstance(r, str) else as_text(r))).strip()
        mn = ((b.get("providerOptions") or {}).get("cursor") or {}).get("modelName")
        if mn:
            m.model = mn
    if role == "assistant" and not m.model and model_hint and model_hint != "default":
        m.model = model_hint
    return m


class CursorCliAdapter(Adapter):
    tool = "cursor-cli"

    def _dbs(self) -> list[Path]:
        d = self.root / "chats"
        return sorted(d.glob("*/*/store.db")) if d.exists() else []

    def chat_ids(self) -> set[str]:
        return {p.parent.name for p in self._dbs()}

    def units(self):
        return [Unit(db.parent.name, [db] + [p for p in (db.parent / "meta.json",) if p.exists()],
                     (lambda db=db: [self.parse(db)])) for db in self._dbs()]

    def backup_items(self):
        for db in self._dbs():
            rel = str(db.parent.relative_to(self.root))
            own = (f"cursor-cli:{db.parent.name}",)
            yield BackupItem(db, f"{rel}/store.db", kind="sqlite", gids=own)
            for side in ("meta.json", "prompt_history.json"):
                if (db.parent / side).exists():
                    yield BackupItem(db.parent / side, f"{rel}/{side}", gids=own)
        proj = self.root / "projects"
        if proj.exists():
            for f in sorted(proj.glob("*/agent-transcripts/**/*.jsonl")):
                rel = f.relative_to(self.root)
                ids = dict.fromkeys((rel.parts[3] if len(rel.parts) > 4 else f.stem, f.stem))
                yield BackupItem(f, str(rel), gids=tuple(f"{t}:{i}" for i in ids for t in ("cursor-cli", "cursor-ide")))

    def parse(self, db: Path):
        s = self.new_session(db.parent.name)
        side = {}
        if (db.parent / "meta.json").exists():
            try:
                side = json.loads((db.parent / "meta.json").read_text())
            except json.JSONDecodeError:
                side = {}
        with sqlite_readonly(db) as c:
            row = c.execute("select value from meta where key='0'").fetchone()
            meta = {}
            if row:
                try:
                    meta = json.loads(bytes.fromhex(row[0]))
                except (ValueError, json.JSONDecodeError):
                    meta = {}
            blobs = dict(c.execute("select id, data from blobs"))
        s.title = meta.get("name") or side.get("title", "")
        s.cwd = side.get("cwd", "")
        s.session_model = meta.get("lastUsedModel") if meta.get("lastUsedModel") not in (None, "default") else None
        s.started_at = iso_from_ms(meta.get("createdAt") or side.get("createdAtMs"))
        s.ended_at = iso_from_ms(side.get("updatedAtMs")) or s.started_at
        if (meta.get("subagentInfo") or {}).get("parentAgentId"):
            s.parent_id = f"cursor-cli:{meta['subagentInfo']['parentAgentId']}"
        order: list[str] = []
        root = blobs.get(meta.get("latestRootBlobId", ""))
        if root:
            try:
                order = [v.hex() for f, wt, v in pb_decode(root) if f == 1 and wt == 2 and isinstance(v, bytes) and len(v) == 32]
            except ProtoError:
                order = []
            if not s.cwd:
                try:
                    ws = [v for f, wt, v in pb_decode(root) if f == 9 and wt == 2]
                    s.cwd = ws[0].decode().replace("file://", "") if ws else ""
                except (ProtoError, UnicodeDecodeError):
                    pass
        if not order:  # fall back to every JSON blob (unordered, best effort)
            order = [k for k, v in blobs.items() if isinstance(v, bytes) and v[:1] == b"{"]
            s.partial = True
        last_ts = s.started_at
        for bid in order:
            d = blobs.get(bid)
            if not d or d[:1] != b"{":
                continue
            try:
                j = json.loads(d)
            except json.JSONDecodeError:
                continue
            role = j.get("role")
            if role == "system":
                continue
            m = _blocks_to_message(role if role in ("user", "assistant", "tool") else "system", j.get("content"), s.session_model)
            if role == "user":
                text, ts, injected = clean_cursor_user(m.text)
                m.text = text
                if injected:
                    m.role = "system"
                if ts:
                    last_ts = ts
            m.ts = last_ts
            s.messages.append(m)
        s.finalize()
        return s


class CursorIdeAdapter(Adapter):
    tool = "cursor-ide"

    @property
    def vscdb(self) -> Path:
        return self.root / "globalStorage" / "state.vscdb"

    @property
    def dot_cursor(self) -> Path:
        return self.cfg.source("cursor-cli")

    def _composers(self) -> dict[str, dict]:
        out = {}
        if not self.vscdb.exists():
            return out
        with sqlite_readonly(self.vscdb) as c:
            try:
                rows = c.execute("select key, value from cursorDiskKV where key like 'composerData:%'").fetchall()
            except sqlite3.Error:
                return out
        for k, v in rows:
            if not v:
                continue
            try:
                d = json.loads(v)
            except (json.JSONDecodeError, TypeError):
                continue
            if d.get("fullConversationHeadersOnly") or d.get("conversation"):
                out[k.split(":", 1)[1]] = d
        return out

    def _ide_transcripts(self, composer_ids: set[str]) -> list[Path]:
        proj = self.dot_cursor / "projects"
        if not proj.exists():
            return []
        cli = CursorCliAdapter(self.cfg).chat_ids()
        out = []
        for f in sorted(proj.glob("*/agent-transcripts/*/*.jsonl")):
            sid = f.stem
            if sid in cli or sid in composer_ids:
                continue
            out.append(f)
        return out

    def units(self):
        comps = self._composers()
        out = [Unit(cid, [self.vscdb], (lambda cid=cid, d=d: [self.parse_composer(cid, d)])) for cid, d in comps.items()]
        for f in self._ide_transcripts(set(comps)):
            out.append(Unit(f.stem, [f], (lambda f=f: [self.parse_transcript(f)])))
        return out

    def backup_items(self):
        if self.vscdb.exists():
            yield BackupItem(self.vscdb, "globalStorage/cursorDiskKV.composer-export.db", kind="export",
                             exporter=self._export_composers)

    def _export_composers(self, dst: Path, keep=None) -> None:
        """Copy only composer/bubble rows (never ItemTable, which holds auth tokens).

        `keep(gid)` limits the export to some sessions (routing).
        Merges into the existing export: rows Cursor has since deleted or blanked are kept.
        """
        import os
        import shutil
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.tmp-{os.getpid()}")
        if tmp.exists():
            tmp.unlink()
        with sqlite_readonly(self.vscdb) as src:
            rows = src.execute("select key, value from cursorDiskKV where key like 'composerData:%' "
                               "or key like 'bubbleId:%' order by key").fetchall()
        if keep:
            rows = [r for r in rows if keep(f"cursor-ide:{r[0].split(':')[1]}")]
        if dst.exists():
            shutil.copy2(dst, tmp)
        out = sqlite3.connect(str(tmp))
        try:
            out.execute("create table if not exists cursorDiskKV (key text primary key, value blob)")
            out.executemany("insert into cursorDiskKV values (?, ?) on conflict(key) do update "
                            "set value = excluded.value where length(excluded.value) > 0", rows)
            out.commit()
        finally:
            out.close()
        os.replace(tmp, dst)

    def parse_composer(self, cid: str, d: dict):
        s = self.new_session(cid)
        s.title = d.get("name", "") or ""
        s.started_at = iso_from_ms(d.get("createdAt"))
        s.ended_at = iso_from_ms(d.get("lastUpdatedAt")) or s.started_at
        mc = (d.get("modelConfig") or {}).get("modelName")
        s.session_model = mc if mc and mc != "default" else None
        headers = d.get("fullConversationHeadersOnly") or []
        with sqlite_readonly(self.vscdb) as c:
            bubbles = {k.split(":")[2]: v for k, v in c.execute(
                # range, not LIKE: LIKE cannot use the key index and scans the whole DB per session
                "select key, value from cursorDiskKV where key >= ? and key < ?",
                (f"bubbleId:{cid}:", f"bubbleId:{cid};"))}
        for h in headers:
            raw = bubbles.get(h.get("bubbleId"))
            if not raw:
                continue
            try:
                b = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            role = "user" if b.get("type") == 1 else "assistant"
            m = Message(seq=0, role=role, ts=norm_ts(b.get("createdAt")), text=b.get("text", "") or "")
            th = b.get("thinking")
            if isinstance(th, dict) and th.get("text"):
                m.thinking = th["text"]
            for tb in b.get("allThinkingBlocks") or []:
                if isinstance(tb, dict) and tb.get("text"):
                    m.thinking = (m.thinking + "\n" + tb["text"]).strip()
            tf = b.get("toolFormerData")
            if isinstance(tf, dict) and tf.get("name"):
                m.tool_calls.append(ToolCall(tf.get("name"), compact_json(tf.get("params") or tf.get("rawArgs") or "")))
            mi = b.get("modelInfo") or {}
            if role == "assistant":
                mn = mi.get("modelName")
                m.model = mn if mn and mn != "default" else s.session_model
                tc = b.get("tokenCount") or {}
                m.tokens_in = tc.get("inputTokens") or None
                m.tokens_out = tc.get("outputTokens") or None
            if not (m.text or m.thinking or m.tool_calls):
                continue
            s.messages.append(m)
            if isinstance(tf, dict) and tf.get("result"):
                s.messages.append(Message(seq=0, role="tool", ts=m.ts, tool_name=tf.get("name"),
                                          text=as_text(tf.get("result"))))
        s.finalize()
        return s

    def parse_transcript(self, f: Path):
        s = self.new_session(f.stem)
        ts = iso_from_ms(f.stat().st_mtime * 1000)
        s.started_at = s.ended_at = ts
        s.cwd = "/" + f.parent.parent.parent.name.replace("-", "/")  # lossy slug; display only
        s.partial = True  # transcripts carry no timestamps/models
        for r in jsonl(f):
            role = r.get("role")
            m = _blocks_to_message("assistant" if role == "assistant" else "user", (r.get("message") or {}).get("content"), None)
            if role == "user":
                text, t2, injected = clean_cursor_user(m.text)
                m.text = text
                m.role = "system" if injected else "user"
            # tool_use blocks in IDE transcripts use {"type":"tool_use","name","input"}
            for b in ((r.get("message") or {}).get("content") or []):
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    m.tool_calls.append(ToolCall(b.get("name", "?"), compact_json(b.get("input", ""))))
            if m.text or m.tool_calls:
                s.messages.append(m)
        s.finalize()
        return s
