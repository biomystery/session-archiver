"""Google Antigravity CLI (`agy`): ~/.gemini/antigravity-cli.

Primary source : brain/<cid>/.system_generated/logs/transcript_full.jsonl
                 (one JSON step per line: USER_INPUT / PLANNER_RESPONSE / GENERIC /
                 SYSTEM_MESSAGE / CHECKPOINT, with model + token counts + error).
Fallback       : conversations/<cid>.db  (protobuf `steps.step_payload`; decoded
                 schema-less, marked partial=True).
Titles         : conversation_summaries.db
Quota telemetry: log/cli-*.log lines "HTTP 429 ... RESOURCE_EXHAUSTED". Logs rotate,
                 so events are persisted to <state>/antigravity_429_events.json and
                 attributed to the session whose time window contains them.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from ..model import Message, ToolCall
from ..util import iso, norm_ts, pb_strings, sqlite_readonly, ts_ms
from .base import Adapter, BackupItem, Unit, compact_json, jsonl

STEP_TYPES = {14: "USER_INPUT", 15: "PLANNER_RESPONSE", 132: "GENERIC", 101: "SYSTEM_MESSAGE", 23: "CHECKPOINT"}
RX_429 = re.compile(r"HTTP 429|code 429|RESOURCE_EXHAUSTED|\b429\b.*quota", re.I)
RX_LOG_429 = re.compile(r"^E(\d{2})(\d{2}) (\d{2}):(\d{2}):(\d{2})\.\d+\s+\d+\s+\S+\] agent executor error: .*(?:HTTP 429|code 429)")
RX_LOG_NAME = re.compile(r"cli-(\d{4})(\d{2})(\d{2})_")
RX_MODEL = re.compile(r"^(?:gemini|claude|gpt)-[\w.\-]+$")
RX_USER_REQ = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
ATTRIBUTION_BEFORE_MS = 5 * 60 * 1000
ATTRIBUTION_AFTER_MS = 30 * 60 * 1000


def clean_user_input(content: str) -> str:
    m = RX_USER_REQ.search(content or "")
    return m.group(1) if m else (content or "")


class AntigravityAdapter(Adapter):
    tool = "antigravity"

    def __init__(self, cfg):
        super().__init__(cfg)
        self._pmap: dict[str, str] | None = None

    # ---------------------------------------------------------- discovery
    def _transcript(self, cid: str) -> Path:
        return self.root / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"

    def _cids(self) -> list[str]:
        cids = set()
        if (self.root / "brain").exists():
            cids |= {p.parent.parent.parent.name for p in (self.root / "brain").glob("*/.system_generated/logs/transcript_full.jsonl")}
        if (self.root / "conversations").exists():
            cids |= {p.stem for p in (self.root / "conversations").glob("*.db")}
        return sorted(cids)

    def _summaries(self) -> dict[str, dict]:
        p = self.root / "conversation_summaries.db"
        out: dict[str, dict] = {}
        if not p.exists():
            return out
        try:
            with sqlite_readonly(p) as c:
                for cid, title, ws, parent in c.execute(
                        "select conversation_id,title,workspace_uris,parent_conversation_id from conversation_summaries"):
                    try:
                        wsl = json.loads(ws or "[]")
                    except json.JSONDecodeError:
                        wsl = []
                    out[cid] = {"title": title, "cwd": (wsl[0].replace("file://", "").replace("%20", " ") if wsl else ""),
                                "parent": parent}
        except Exception:
            pass
        return out

    # ---------------------------------------------------------- 429 events
    @property
    def _events_path(self) -> Path:
        return self.cfg.state_dir / "antigravity_429_events.json"

    def collect_429_events(self) -> list[str]:
        """Merge 429 events from current logs into the persisted event set (logs rotate)."""
        events = set()
        if self._events_path.exists():
            events |= set(json.loads(self._events_path.read_text()))
        logdir = self.root / "log"
        for lf in sorted(logdir.glob("cli-*.log")) if logdir.exists() else []:
            mname = RX_LOG_NAME.search(lf.name)
            year = int(mname.group(1)) if mname else datetime.now().year
            fmonth = int(mname.group(2)) if mname else 1
            try:
                with open(lf, errors="replace") as f:
                    for line in f:
                        if "429" not in line:
                            continue
                        m = RX_LOG_429.match(line)
                        if not m:
                            continue
                        mo, d, hh, mm, ss = map(int, m.groups())
                        y = year + (1 if mo < fmonth else 0)
                        events.add(iso(datetime(y, mo, d, hh, mm, ss)))  # local -> UTC
            except OSError:
                continue
        ev = sorted(events)
        if ev:
            self._events_path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(ev)
            if not self._events_path.exists() or self._events_path.read_text() != data:
                self._events_path.write_text(data)
        return ev

    def _window(self, cid: str) -> tuple[int, int] | None:
        tp = self._transcript(cid)
        if not tp.exists():
            return None
        first = last = None
        for r in jsonl(tp):
            t = ts_ms(norm_ts(r.get("created_at")))
            if t:
                first = t if first is None else min(first, t)
                last = t if last is None else max(last, t)
        return (first, last) if first else None

    def attribute_429(self) -> tuple[dict[str, list[str]], list[str]]:
        events = self.collect_429_events()
        wins = {cid: w for cid in self._cids() if (w := self._window(cid))}
        attributed: dict[str, list[str]] = {}
        unattributed = []
        for e in events:
            t = ts_ms(e)
            cands = [(w[0], cid) for cid, w in wins.items()
                     if w[0] - ATTRIBUTION_BEFORE_MS <= t <= w[1] + ATTRIBUTION_AFTER_MS]
            if cands:
                attributed.setdefault(max(cands)[1], []).append(e)
            else:
                unattributed.append(e)
        return attributed, unattributed

    # ---------------------------------------------------------- model backfill
    def _gen_models(self, cid: str) -> list[tuple[str | None, str | None]]:
        """Per-generation (placeholder, raw model string) from conversations/<cid>.db gen_metadata.

        Older agy versions omit `model` in transcript_full.jsonl; gen_metadata has one row per
        PLANNER_RESPONSE (same order) carrying e.g. MODEL_PLACEHOLDER_M318 + 'gemini-3.8-flash-…'.
        """
        db = self.root / "conversations" / f"{cid}.db"
        out: list[tuple[str | None, str | None]] = []
        if not db.exists():
            return out
        try:
            with sqlite_readonly(db) as c:
                rows = c.execute("select data from gen_metadata order by idx").fetchall()
        except Exception:
            return out
        for (b,) in rows:
            ss = pb_strings(b) if b else []
            ph = next((x for x in ss if x.startswith("MODEL_PLACEHOLDER")), None)
            nm = next((x for x in ss if RX_MODEL.match(x)), None)
            out.append((ph, nm))
        return out

    def placeholder_map(self) -> dict[str, str]:
        """Learn placeholder -> display model name from sessions that record both."""
        if self._pmap is not None:
            return self._pmap
        votes: dict[str, dict[str, int]] = {}
        for cid in self._cids():
            tp = self._transcript(cid)
            if not tp.exists():
                continue
            steps = {}
            for r in jsonl(tp):
                steps[r.get("step_index", len(steps))] = r
            planner = [steps[i].get("model") for i in sorted(steps) if steps[i].get("type") == "PLANNER_RESPONSE"]
            gens = self._gen_models(cid)
            if len(gens) != len(planner):
                continue
            for model, (ph, _nm) in zip(planner, gens):
                if model and ph:
                    votes.setdefault(ph, {}).setdefault(model, 0)
                    votes[ph][model] += 1
        self._pmap = {ph: max(c, key=c.get) for ph, c in votes.items()}
        return self._pmap

    # ---------------------------------------------------------- units
    def units(self):
        summaries = self._summaries()
        attributed, _ = self.attribute_429()
        out = []
        sumdb = self.root / "conversation_summaries.db"
        for cid in self._cids():
            tp = self._transcript(cid)
            db = self.root / "conversations" / f"{cid}.db"
            paths = [p for p in (tp, db, sumdb) if p.exists()]
            ev = attributed.get(cid, [])
            out.append(Unit(cid, paths, (lambda cid=cid, ev=ev: [self.parse(cid, summaries.get(cid, {}), ev)]),
                            extra_fp=",".join(ev)))
        return out

    def backup_items(self):
        for cid in self._cids():
            tp = self._transcript(cid)
            if tp.exists():
                yield BackupItem(tp, f"brain/{cid}/transcript_full.jsonl", gids=(f"antigravity:{cid}",))
            db = self.root / "conversations" / f"{cid}.db"
            if db.exists():
                yield BackupItem(db, f"conversations/{cid}.db", kind="sqlite", gids=(f"antigravity:{cid}",))
        sumdb = self.root / "conversation_summaries.db"
        if sumdb.exists():
            yield BackupItem(sumdb, "conversation_summaries.db", kind="sqlite")
        hist = self.root / "history.jsonl"
        if hist.exists():
            yield BackupItem(hist, "history.jsonl")

    # ---------------------------------------------------------- parsing
    def parse(self, cid: str, summ: dict, events_429: list[str]):
        s = self.new_session(cid)
        s.title = summ.get("title", "") or ""
        s.cwd = summ.get("cwd", "") or ""
        if summ.get("parent"):
            s.parent_id = f"antigravity:{summ['parent']}"
        tp = self._transcript(cid)
        if tp.exists():
            s.messages = self._from_transcript(tp)
            planner = [m for m in s.messages if m.role == "assistant"]
            if any(m.model is None for m in planner):
                gens = self._gen_models(cid)
                if len(gens) == len(planner):
                    pmap = self.placeholder_map()
                    for m, (ph, nm) in zip(planner, gens):
                        if m.model is None:
                            m.model = pmap.get(ph or "")  # unmapped placeholders stay unknown
        else:
            s.messages = self._from_db(self.root / "conversations" / f"{cid}.db")
            s.partial = True
        for e in sorted(events_429):  # log-sourced 429s become timestamped rate_limited steps
            ev = Message(seq=0, role="system", ts=e, status="rate_limited",
                         error="HTTP 429 RESOURCE_EXHAUSTED (from agy cli log)")
            pos = next((i for i, m in enumerate(s.messages) if m.ts and m.ts > e), len(s.messages))
            s.messages.insert(pos, ev)
        s.finalize()
        return s

    def _from_transcript(self, tp: Path) -> list[Message]:
        msgs: list[Message] = []
        steps = {}
        for r in jsonl(tp):  # steps may be rewritten (RUNNING -> DONE): last write wins
            steps[r.get("step_index", len(steps))] = r
        prev_ms = None
        for idx in sorted(steps):
            r = steps[idx]
            typ = r.get("type")
            ts = norm_ts(r.get("created_at"))
            cur_ms = ts_ms(ts)
            err = r.get("error")
            err_s = err if isinstance(err, str) else (compact_json(err) if err else None)
            status = "ok"
            if r.get("status") == "ERROR" or err_s:
                status = "rate_limited" if err_s and RX_429.search(err_s) else "error"
            if typ == "USER_INPUT":
                m = Message(seq=0, role="user", ts=ts, text=clean_user_input(r.get("content", "")))
            elif typ == "PLANNER_RESPONSE":
                m = Message(seq=0, role="assistant", ts=ts, text=r.get("content", "") or "",
                            thinking=r.get("thinking", "") or "", model=r.get("model"),
                            tokens_in=r.get("input_tokens"), tokens_out=r.get("output_tokens"),
                            tokens_cache_read=r.get("cache_read_tokens"))
                for tc in r.get("tool_calls") or []:
                    m.tool_calls.append(ToolCall(tc.get("name", "?"), compact_json(tc.get("args", tc.get("arguments", "")))))
                if prev_ms is not None and cur_ms is not None:
                    m.latency_ms = max(0, cur_ms - prev_ms)
            elif typ == "GENERIC":
                m = Message(seq=0, role="tool", ts=ts, text=r.get("content", "") or "")
            elif typ == "CHECKPOINT":
                m = Message(seq=0, role="system", ts=ts, text=r.get("content", "") or "",
                            tokens_in=r.get("input_tokens"), tokens_out=r.get("output_tokens"),
                            tokens_cache_read=r.get("cache_read_tokens"))
            else:
                m = Message(seq=0, role="system", ts=ts, text=r.get("content", "") or "")
            m.status = status if status != "ok" else m.status
            if err_s:
                m.error = err_s[:300]
            if r.get("media"):
                m.text = (m.text + "\n[media]").strip()
            prev_ms = cur_ms if cur_ms is not None else prev_ms
            msgs.append(m)
        return msgs

    def _from_db(self, db: Path) -> list[Message]:
        msgs: list[Message] = []
        if not db.exists():
            return msgs
        rx_uuid = re.compile(r"^[0-9a-f\-]{32,36}$")
        with sqlite_readonly(db) as c:
            for idx, st, payload in c.execute("select idx, step_type, step_payload from steps order by idx"):
                typ = STEP_TYPES.get(st)
                if not typ or not payload:
                    continue
                strs = [x for x in pb_strings(payload, min_len=2) if not rx_uuid.match(x) and not x.startswith("file://")]
                text = "\n".join(strs)
                role = {"USER_INPUT": "user", "PLANNER_RESPONSE": "assistant", "GENERIC": "tool"}.get(typ, "system")
                if role == "user":
                    text = clean_user_input(text)
                msgs.append(Message(seq=0, role=role, text=text))
        return msgs
