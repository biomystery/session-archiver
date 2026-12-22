"""`audit`: scan Markdown repo + norm/ for un-redacted secrets (exit 1 on any hit)."""
from __future__ import annotations

import gzip
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .redact import find_leaks


@dataclass
class AuditReport:
    files_scanned: int = 0
    bytes_scanned: int = 0
    leaks: list[tuple[str, str, str]] = field(default_factory=list)  # (file, label, masked)
    home_path_hits: int = 0
    by_label: Counter = field(default_factory=Counter)

    @property
    def ok(self) -> bool:
        return not self.leaks


def _mask(s: str) -> str:
    return (s[:4] + "…" + s[-2:]) if len(s) > 8 else s[:2] + "…"


def _strings(o):
    if isinstance(o, str):
        yield o
    elif isinstance(o, dict):
        for v in o.values():
            yield from _strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from _strings(v)


def _scan_text(rep: AuditReport, name: str, text: str, home: str) -> None:
    rep.bytes_scanned += len(text)
    for label, val in find_leaks(text):
        rep.leaks.append((name, label, _mask(val)))
        rep.by_label[label] += 1
    if home and home in text:
        rep.home_path_hits += text.count(home)


def run_audit(cfg: Config, include_norm: bool = True, all_machines: bool = False) -> AuditReport:
    rep = AuditReport()
    home = str(cfg.home) if cfg.normalize_home else ""
    targets: list[Path] = []
    if cfg.archive_repo and cfg.archive_repo.exists():
        targets += [p for p in cfg.archive_repo.rglob("*") if p.is_file() and ".git" not in p.parts]
    if include_norm:
        root = cfg.norm_root if all_machines else cfg.norm_dir
        if root.exists():
            targets += sorted(root.rglob("*.jsonl.gz"))
    for p in targets:
        rep.files_scanned += 1
        if p.name.endswith(".jsonl.gz"):
            with gzip.open(p, "rt", encoding="utf-8") as f:
                for line in f:
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    for s in _strings(obj):
                        _scan_text(rep, str(p), s, home)
        else:
            try:
                _scan_text(rep, str(p), p.read_text(encoding="utf-8"), home)
            except UnicodeDecodeError:
                continue
    return rep
