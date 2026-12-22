"""Optional per-session routing between two profiles, `personal` and `work`.

With a [route] table in the config, `sync` and `backup` only handle sessions that
route to this config's profile. Default-deny: anything not clearly work or
personal is *held* (stored nowhere) until a decision is recorded.

  1. a recorded decision (`route --apply FILE.csv`) wins
  2. a sub-session follows its parent; if it carries work signals of its own
     while the parent is personal, it is held
  3. cwd matches work_paths                       -> work
  4. cwd matches personal_paths, no work signal   -> personal
     (signals are looked for in the transcript *and* in the raw files to be copied)
  5. everything else                              -> hold
"""
from __future__ import annotations

import csv
import json
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .adapters import get_adapters
from .model import Session
from .util import atomic_write_bytes, sqlite_readonly

HOLD = "hold"
PROFILES = ("work", "personal")
KEYS = {"decisions", "work_paths", "personal_paths", "work_terms"}
RX_PROJECT = re.compile(r"/(?:projects|workspace|repos|code)/([\w.-]+)", re.I)


@dataclass
class Route:
    profile: str
    reason: str
    suggestion: str = ""
    title: str = ""
    started: str = ""
    n_messages: int = 0
    parent: str | None = None
    folder: str = ""
    work_hit: int = 0  # number of work signals in the transcript
    decided: bool = False


def session_text(s: Session) -> str:
    parts = [s.title or "", s.cwd or ""]
    for m in s.messages:
        parts += [m.text or "", m.thinking or "", m.error or ""]
        parts += [tc.input or "" for tc in m.tool_calls]
    return "\n".join(parts)


def cursor_workspaces(user_dir: Path) -> dict[str, str]:
    """composer id -> workspace folder, from each workspace's own state DB."""
    out: dict[str, str] = {}
    for d in sorted((user_dir / "workspaceStorage").glob("*")):
        try:
            w = json.loads((d / "workspace.json").read_text())
            folder = urllib.parse.unquote(w.get("folder") or w.get("workspace") or "")
            with sqlite_readonly(d / "state.vscdb") as c:
                row = c.execute("select value from ItemTable where key='composer.composerData'").fetchone()
            for x in json.loads(row[0]).get("allComposers", []) if row else []:
                out[x["composerId"]] = folder
        except Exception:
            continue  # only feeds suggestions for held sessions; never a routing decision
    return out


class Router:
    def __init__(self, cfg):
        r = cfg.route
        unknown = set(r) - KEYS
        if unknown:  # a misspelled work_terms would silently disable the guard
            raise ValueError(f"unknown [route] keys: {sorted(unknown)} (expected {sorted(KEYS)})")
        self.cfg = cfg
        self.work_paths = [re.compile(p, re.I) for p in r.get("work_paths", [])]
        self.personal_paths = [re.compile(p, re.I) for p in r.get("personal_paths", [])]
        self.work_terms = [re.compile(p, re.I) for p in r.get("work_terms", [])]
        self.decisions_path = Path(r.get("decisions", "~/.config/session-archiver/decisions.json")).expanduser()
        self.decisions: dict[str, str] = (
            json.loads(self.decisions_path.read_text()) if self.decisions_path.exists() else {})
        bad = {v for v in self.decisions.values() if v not in PROFILES + (HOLD,)}
        if bad:
            raise ValueError(f"invalid decisions in {self.decisions_path}: {sorted(bad)}")
        self.routes: dict[str, Route] = {}
        self.errors: list[str] = []

    @staticmethod
    def _any(rxs, text: str) -> bool:
        return any(rx.search(text) for rx in rxs)

    def classify(self, s: Session, folder_hint: str = "") -> Route:
        cwd = urllib.parse.unquote(s.cwd or "")
        text = session_text(s)
        hit = sum(sum(1 for _ in rx.finditer(text)) for rx in self.work_terms + self.work_paths)
        base = dict(title=s.title or "", started=s.started_at or "", n_messages=len(s.messages),
                    parent=s.parent_id, folder=cwd or folder_hint, work_hit=hit)
        if s.gid in self.decisions:
            return Route(self.decisions[s.gid], "decision", decided=True, **base)
        # a transcript-only cwd is rebuilt from a lossy slug, so it is a hint, not evidence
        if cwd and not (s.tool == "cursor-ide" and s.partial):
            if self._any(self.work_paths, cwd):
                return Route("work", "work folder", **base)
            if self._any(self.personal_paths, cwd):
                if not hit and s.tool == "claude-history":
                    return Route(HOLD, "only prompts survive", "personal", **base)
                if not hit:
                    return Route("personal", "personal folder, no work signals", **base)
                return Route(HOLD, "personal folder but mentions work", "", **base)
            return Route(HOLD, "folder not in any rule", "work" if hit else "", **base)
        folder = folder_hint
        if not folder:
            top = Counter(m.lower() for m in RX_PROJECT.findall(text)).most_common(1)
            folder = f"/projects/{top[0][0]}" if top else ""
        base["folder"] = folder
        if self._any(self.work_paths, folder):
            sug = "work"
        elif self._any(self.personal_paths, folder) and not hit:
            sug = "personal"
        else:
            sug = "work" if hit and not self._any(self.personal_paths, folder) else ""
        return Route(HOLD, "no folder recorded", sug, **base)

    def raw_hit(self, files) -> int:
        """Work signals in raw files: SQLite/protobuf stores hold more than the parsed transcript."""
        n = 0
        for f in files:
            for p in (f, Path(str(f) + "-wal")):
                if p.exists():
                    text = p.read_bytes().decode("utf-8", "ignore")
                    n += sum(sum(1 for _ in rx.finditer(text)) for rx in self.work_terms + self.work_paths)
        return n

    def build(self) -> "Router":
        """Classify every session of every tool (parents may live in any unit)."""
        ws = cursor_workspaces(self.cfg.source("cursor-ide"))
        raw: dict[str, Route] = {}
        for ad in get_adapters(self.cfg):
            if not ad.available():
                continue
            files: dict[str, list[Path]] = {}
            for item in ad.backup_items():
                for g in item.gids:
                    files.setdefault(g, []).append(item.src)
            for u in ad.units():
                try:
                    for s in u.load():
                        r = self.classify(s, ws.get(s.source_id, ""))
                        if r.profile == "personal" and not r.decided:
                            r.work_hit = self.raw_hit(files.get(s.gid, ()))
                            if r.work_hit:
                                r.profile, r.reason = HOLD, "personal folder but raw files mention work"
                        raw[s.gid] = r
                except Exception as e:  # unrouted -> never exported
                    self.errors.append(f"{ad.tool}:{u.source_id}: {e!r}")
        done: dict[str, Route] = {}

        def resolve(gid: str, seen: frozenset) -> Route:
            if gid in done:
                return done[gid]
            r = raw[gid]
            if not r.decided and r.parent and r.parent not in seen:
                if r.parent not in raw:
                    if r.profile == "personal":
                        r.profile, r.reason = HOLD, "parent session not found"
                else:
                    p = resolve(r.parent, seen | {gid})
                    if p.profile == "personal" and r.work_hit:
                        r.profile, r.reason = HOLD, "parent is personal but this mentions work"
                    else:
                        r.profile, r.reason = p.profile, f"follows parent ({p.reason})"
                        r.suggestion = p.suggestion
            done[gid] = r
            return r

        for gid in raw:
            resolve(gid, frozenset())
        self.routes = done
        return self

    def mine(self, gid: str) -> bool:
        r = self.routes.get(gid)
        return bool(r and r.profile == self.cfg.profile)

    def allows(self, gids) -> bool:
        """Raw file may be copied: at least one owner is known and every known owner is ours."""
        known = [g for g in gids or () if g in self.routes]
        return bool(known) and all(self.mine(g) for g in known)

    def write_review(self, path: Path) -> int:
        held = sorted(((g, r) for g, r in self.routes.items() if r.profile == HOLD),
                      key=lambda x: (x[1].reason, x[1].suggestion, x[1].folder, x[1].started))
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["decision", "suggestion", "reason", "title", "folder", "started", "messages", "work_mentions", "gid"])
            for g, r in held:
                title = r.title.replace("\n", " ")[:160]
                if title[:1] in "=+-@":
                    title = "'" + title  # do not let a spreadsheet evaluate a title
                w.writerow(["", r.suggestion, r.reason, title, r.folder, r.started[:10], r.n_messages, r.work_hit, g])
        return len(held)

    def apply_review(self, path: Path) -> Counter:
        n: Counter = Counter()
        new = dict(self.decisions)
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                d = (row.get("decision") or "").strip().lower()
                if not d:
                    continue
                if d not in PROFILES + (HOLD,):
                    raise ValueError(f"decision must be work, personal or hold, got {d!r} for {row['gid']}")
                new[row["gid"]] = d
                n[d] += 1
        self.decisions_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(self.decisions_path, json.dumps(new, indent=0, sort_keys=True).encode())
        self.decisions = new
        return n


def get_router(cfg) -> Router | None:
    if cfg.route is None:  # an empty table still routes: it holds everything
        return None
    if cfg.profile not in PROFILES:
        raise ValueError(f"[route] needs profile work or personal, not {cfg.profile!r}")
    if cfg.router is None:
        cfg.router = Router(cfg).build()
    return cfg.router
