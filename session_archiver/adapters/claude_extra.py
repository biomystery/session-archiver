"""Claude sessions outside ~/.claude/projects.

claude-desktop : the desktop app's local agent sessions; same JSONL, one private
                 `.claude` per session, folder/title in a sibling local_<id>.json.
claude-history : prompts in ~/.claude/history.jsonl of sessions whose transcript
                 has already been deleted (user side only, hence `partial`).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..model import Message
from ..util import iso_from_ms
from .base import Adapter, BackupItem, Unit, jsonl
from .claude import ClaudeAdapter


class ClaudeDesktopAdapter(ClaudeAdapter):
    tool = "claude-desktop"

    def _files(self) -> list[Path]:
        if not self.root.exists():
            return []
        return (sorted(self.root.glob("**/.claude/projects/*/*.jsonl"))
                + sorted(self.root.glob("**/.claude/projects/*/*/subagents/*.jsonl")))

    def _box(self, f: Path) -> Path:
        """The per-session folder that holds the private `.claude`."""
        rel = f.relative_to(self.root).parts
        return self.root.joinpath(*rel[:rel.index(".claude")])

    def backup_items(self):
        for f in self._files():
            sid = f"{f.parent.parent.name}/{f.stem}" if f.parent.name == "subagents" else f.stem
            # flattened: the native path repeats its own folder names and exceeds OneDrive's 400-char limit
            box = self._box(f).name
            yield BackupItem(f, f"{box}/{sid}.jsonl", gids=(f"{self.tool}:{sid}",))

    def parse(self, path: Path, sid: str, parent: str | None):
        s = super().parse(path, sid, parent)
        box = self._box(path)
        try:
            meta = json.loads(box.with_name(box.name + ".json").read_text())
        except (OSError, json.JSONDecodeError):
            meta = {}
        folders = [f for f in meta.get("userSelectedFolders") or [] if isinstance(f, str)]
        s.cwd = folders[0] if folders else ""  # the recorded cwd is only a sandbox path
        if not parent:
            s.title = meta.get("title") or s.title
        return s


class ClaudeHistoryAdapter(Adapter):
    tool = "claude-history"

    def available(self) -> bool:
        return (self.root / "history.jsonl").exists()

    def units(self):
        have = {f.stem for f in (self.root / "projects").glob("*/*.jsonl")}
        kept = self.cfg.norm_dir / "claude"  # archived in full before it was deleted
        rows: dict[str, list[dict]] = {}
        for r in jsonl(self.root / "history.jsonl"):
            sid = r.get("sessionId")
            if sid and sid not in have:
                rows.setdefault(sid, []).append(r)
        out = []
        for sid, rs in rows.items():
            if (kept / f"{sid}.jsonl.gz").exists():
                continue
            fp = hashlib.sha256(json.dumps(rs, sort_keys=True).encode()).hexdigest()
            out.append(Unit(sid, [], (lambda sid=sid, rs=rs: [self.parse(sid, rs)]), extra_fp=fp))
        return out

    def parse(self, sid: str, rows: list[dict]):
        s = self.new_session(sid)
        s.partial = True
        s.cwd = rows[0].get("project") or ""
        for r in rows:
            text = r.get("display") or ""
            for p in (r.get("pastedContents") or {}).values():
                if isinstance(p, dict) and isinstance(p.get("content"), str):
                    text += "\n\n[pasted]\n" + p["content"]
            if text.strip():
                s.messages.append(Message(seq=0, role="user", ts=iso_from_ms(r.get("timestamp")), text=text))
        first = next((m.text for m in s.messages if not m.text.startswith("/")), "")
        s.title = ("(prompts only) " + " ".join(first.split())[:80]).strip()
        s.finalize()
        return s
