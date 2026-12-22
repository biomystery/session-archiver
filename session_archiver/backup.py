"""Tier 0: raw cold backup -> <onedrive>/raw/<profile>/<machine>/<tool>/...

Guarantees
- Strict allowlist: only files declared by adapters' `backup_items()`; a
  denylist guard additionally refuses credentials/config/cache/log/bin paths.
- Append-only: files are never deleted from the backup when the source
  disappears (that is the point: survive tool retention/cleanup). When a source
  is rewritten rather than appended to, the previous copy is kept as
  `<name>.prev-<UTC>`.
- WAL-safe: SQLite sources are snapshotted with `Connection.backup()` and
  installed via atomic rename; plain files are copied to a temp name + rename.
"""
from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .adapters import BackupItem, get_adapters
from .config import Config
from .route import get_router
from .state import JsonState
from .util import sqlite_snapshot

DENY_NAMES = {"auth.json", "auth.json.lock", "settings.json", "settings.local.json", "credentials.json",
              ".credentials.json", "config.toml", "config.json", "mcp.json", "mcp-auth.json",
              "installation_id", "statsig-cache.json", "cli-config.json"}
DENY_DIRS = {"cache", "caches", "log", "logs", "bin", "plugins", "extensions", "shell_snapshots",
             "media_cas", "updater", "tmp", "packages", "sandbox-policies"}


class BackupRefused(ValueError):
    pass


def check_allowed(item: BackupItem, root: Path) -> None:
    parts = item.src.parts
    if item.src.name in DENY_NAMES:
        raise BackupRefused(f"denylisted file: {item.src}")
    try:
        rel_parts = item.src.relative_to(root).parts[:-1]
    except ValueError:
        rel_parts = parts[:-1]
    # deny tool-level dirs (e.g. antigravity-cli/log/, ~/.codex/cache/), not nested
    # session paths such as brain/<id>/.system_generated/logs/transcript_full.jsonl
    bad = DENY_DIRS.intersection([rel_parts[0].lower()] if rel_parts else [])
    if bad:
        raise BackupRefused(f"denylisted dir {bad}: {item.src}")
    if ".." in Path(item.rel).parts or Path(item.rel).is_absolute():
        raise BackupRefused(f"unsafe destination: {item.rel}")


def _fp(p: Path) -> str:
    parts = []
    for q in (p, Path(str(p) + "-wal")):
        if q.exists():
            st = q.stat()
            parts.append(f"{st.st_size}:{st.st_mtime_ns}")
    return "|".join(parts)


def _prefix_matches(src: Path, dst: Path) -> bool:
    """True if dst is a byte-prefix of src (pure append since last copy)."""
    n = dst.stat().st_size
    if src.stat().st_size < n:
        return False
    h1, h2 = hashlib.sha256(), hashlib.sha256()
    with open(src, "rb") as a, open(dst, "rb") as b:
        remaining = n
        while remaining:
            chunk = min(remaining, 1 << 20)
            h1.update(a.read(chunk))
            h2.update(b.read(chunk))
            remaining -= chunk
    return h1.digest() == h2.digest()


def _copy_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp-{os.getpid()}")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


@dataclass
class BackupReport:
    copied: int = 0
    updated: int = 0
    unchanged: int = 0
    versioned: int = 0
    routed_out: int = 0  # belongs to another profile, is held, or mixes sessions
    refused: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    bytes_written: int = 0
    per_tool: dict = field(default_factory=dict)


def run_backup(cfg: Config, tools=None, dry_run: bool = False) -> BackupReport:
    rep = BackupReport()
    if not cfg.raw_dir:
        rep.errors.append("no onedrive path configured; raw backup disabled")
        return rep
    state = JsonState(cfg.state_dir / "backup_manifest.json")
    router = get_router(cfg)
    if router:
        rep.errors += [f"not routed, so not backed up: {e}" for e in router.errors]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for ad in get_adapters(cfg, tools):
        if not ad.available():
            continue
        t = rep.per_tool.setdefault(ad.tool, {"files": 0, "written": 0})
        for item in ad.backup_items():
            try:
                check_allowed(item, ad.root)
            except BackupRefused as e:
                rep.refused.append(str(e))
                continue
            if router and item.kind != "export" and not router.allows(item.gids):
                rep.routed_out += 1
                continue
            dst = cfg.raw_dir / ad.tool / item.rel
            key = f"{ad.tool}/{item.rel}"
            fp = _fp(item.src)
            if router and item.kind == "export":  # re-export when a routing decision changes
                fp += "|" + hashlib.sha256("\n".join(sorted(
                    g for g in router.routes if router.mine(g))).encode()).hexdigest()[:16]
            t["files"] += 1
            if state.get(key) == fp and dst.exists():
                rep.unchanged += 1
                continue
            if dry_run:
                rep.copied += 1
                continue
            try:
                existed = dst.exists()
                if item.kind == "sqlite":
                    if existed:
                        old = dst.stat().st_size
                        sqlite_snapshot(item.src, dst.with_name(dst.name + ".new"))
                        new = dst.with_name(dst.name + ".new")
                        if new.stat().st_size < old * 0.9:  # shrank a lot: keep the old snapshot
                            os.replace(dst, dst.with_name(f"{dst.name}.prev-{stamp}"))
                            rep.versioned += 1
                        os.replace(new, dst)
                    else:
                        sqlite_snapshot(item.src, dst)
                elif item.kind == "export":
                    assert item.exporter is not None
                    if router:
                        item.exporter(dst, router.mine)
                    else:
                        item.exporter(dst)
                else:
                    if existed and not _prefix_matches(item.src, dst):
                        os.replace(dst, dst.with_name(f"{dst.name}.prev-{stamp}"))
                        rep.versioned += 1
                    _copy_atomic(item.src, dst)
                rep.bytes_written += dst.stat().st_size
                t["written"] += 1
                if existed:
                    rep.updated += 1
                else:
                    rep.copied += 1
                state[key] = fp
            except Exception as e:  # keep going; report at the end
                rep.errors.append(f"{key}: {e!r}")
    if not dry_run:
        state.save()
    return rep
