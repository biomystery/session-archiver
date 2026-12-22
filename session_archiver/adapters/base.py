"""Adapter interface.

An adapter discovers *units* (one source session, usually one file or DB) and
turns each into a canonical `Session`. It also declares the strict allowlist of
raw files that `backup` may copy (never auth/settings/cache/log/bin).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from ..config import Config
from ..model import Session


@dataclass
class Unit:
    source_id: str
    paths: list[Path]
    load: Callable[[], list[Session]]
    extra_fp: str = ""  # extra fingerprint material (e.g. attributed log events)

    def fingerprint(self) -> str:
        parts = []
        for p in sorted(self.paths):
            try:
                st = p.stat()
                parts.append(f"{p}:{st.st_size}:{st.st_mtime_ns}")
            except FileNotFoundError:
                parts.append(f"{p}:missing")
            for suf in ("-wal",):
                side = Path(str(p) + suf)
                if side.exists():
                    st = side.stat()
                    parts.append(f"{side}:{st.st_size}:{st.st_mtime_ns}")
        return json.dumps([parts, self.extra_fp])


@dataclass
class BackupItem:
    src: Path
    rel: str  # destination relative to raw/<profile>/<machine>/<tool>/
    kind: str = "file"  # file | sqlite | export
    exporter: Callable[..., None] | None = field(default=None, repr=False)
    gids: tuple[str, ...] = ()  # owning session(s); empty = shared by many sessions


class Adapter:
    tool = "base"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.root = cfg.source(self.tool)

    def available(self) -> bool:
        return self.root.exists()

    def units(self) -> list[Unit]:
        raise NotImplementedError

    def backup_items(self) -> Iterable[BackupItem]:
        return []

    def new_session(self, source_id: str) -> Session:
        return Session(tool=self.tool, source_id=source_id, machine=self.cfg.machine, profile=self.cfg.profile)


def jsonl(path: Path) -> Iterable[dict]:
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue  # tolerate a partially written last line of a live session
            if isinstance(r, dict):
                yield r


def as_text(v) -> str:
    """Flatten heterogeneous content (str / list of blocks / dict) into text."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        parts = []
        for b in v:
            if isinstance(b, dict):
                t = b.get("type")
                if t in ("image", "input_image") or "image" in str(t):
                    parts.append("[image]")
                elif "text" in b and isinstance(b["text"], str):
                    parts.append(b["text"])
                elif "content" in b:
                    parts.append(as_text(b["content"]))
            else:
                parts.append(as_text(b))
        return "\n".join(p for p in parts if p)
    if isinstance(v, dict):
        if "text" in v and isinstance(v["text"], str):
            return v["text"]
        if "content" in v:
            return as_text(v["content"])
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def compact_json(v) -> str:
    if isinstance(v, str):
        return v
    try:
        return json.dumps(v, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(v)
