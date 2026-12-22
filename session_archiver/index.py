"""Tier 1b: SQLite index with dual FTS5 (unicode61 for words, trigram for CJK/substrings).

Both FTS tables are external-content tables over `messages.body`, so message
text is stored once. Query routing:
  * no CJK                      -> messages_fts  (unicode61, bm25)
  * CJK, every term >= 3 chars  -> messages_tri  (trigram MATCH)
  * CJK term shorter than 3     -> LIKE scan (trigram cannot match < 3 chars)
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from .model import Session

BODY_TOOL_RESULT_CAP = 4000
BODY_CAP = 20000

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sessions (
  gid TEXT PRIMARY KEY, session_hash TEXT, tool TEXT, source_id TEXT, machine TEXT, profile TEXT,
  title TEXT, cwd TEXT, started_at TEXT, ended_at TEXT, parent_id TEXT,
  primary_model TEXT, models_used TEXT,
  n_messages INT, n_user INT, n_assistant INT, n_tool_calls INT,
  tokens_in INT, tokens_out INT, tokens_cache_read INT, tokens_cache_write INT, tokens_thinking INT,
  latency_ms INT, error_429_count INT, error_count INT, partial INT,
  content_hash TEXT, md_path TEXT
);
CREATE INDEX IF NOT EXISTS sessions_tool ON sessions(tool, started_at);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, gid TEXT NOT NULL, seq INT, role TEXT, ts TEXT, model TEXT,
  n_tool_calls INT, tool_names TEXT,
  tokens_in INT, tokens_out INT, tokens_cache_read INT, tokens_cache_write INT, tokens_thinking INT,
  latency_ms INT, status TEXT, body TEXT
);
CREATE INDEX IF NOT EXISTS messages_gid ON messages(gid, seq);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  body, content='messages', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE IF NOT EXISTS messages_tri USING fts5(
  body, content='messages', content_rowid='id', tokenize='trigram');
"""

CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.executescript(SCHEMA)
    return con


def connect_read(path: Path) -> sqlite3.Connection:
    """For search/show/stats/telemetry. Agents often run these in a read-only sandbox, where SQLite
    cannot create the -shm file a WAL database needs; then open the file as immutable instead."""
    if not path.exists():
        raise FileNotFoundError(f"no index at {path}; run `session-archiver sync` first")
    con = sqlite3.connect(str(path))
    try:
        con.execute("SELECT 1 FROM sessions LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        con.close()
        wal = Path(str(path) + "-wal")
        if wal.exists() and wal.stat().st_size:
            raise  # immutable would silently miss rows that are still in the -wal
        con = sqlite3.connect(f"{path.resolve().as_uri()}?immutable=1", uri=True)
    con.execute("PRAGMA temp_store=MEMORY")  # no temp files in a read-only sandbox
    return con


def message_body(m) -> str:
    parts = []
    if m.text:
        parts.append(m.text[:BODY_TOOL_RESULT_CAP] if m.role == "tool" else m.text)
    if m.thinking:
        parts.append(m.thinking)
    for tc in m.tool_calls:
        parts.append(f"{tc.name} {tc.input[:2000]}")
    if m.error:
        parts.append(m.error)
    return "\n".join(parts)[:BODY_CAP]


def delete_session(con: sqlite3.Connection, gid: str) -> None:
    rows = con.execute("SELECT id, body FROM messages WHERE gid=?", (gid,)).fetchall()
    con.executemany("INSERT INTO messages_fts(messages_fts, rowid, body) VALUES('delete', ?, ?)", rows)
    con.executemany("INSERT INTO messages_tri(messages_tri, rowid, body) VALUES('delete', ?, ?)", rows)
    con.execute("DELETE FROM messages WHERE gid=?", (gid,))
    con.execute("DELETE FROM sessions WHERE gid=?", (gid,))


def upsert_session(con: sqlite3.Connection, s: Session, content_hash: str, md_path: str | None) -> None:
    delete_session(con, s.gid)
    h = s.header()
    con.execute(
        """INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (s.gid, s.session_hash, s.tool, s.source_id, s.machine, s.profile, s.title, s.cwd,
         s.started_at, s.ended_at, s.parent_id, h["primary_model"], json.dumps(h["models_used"]),
         h["n_messages"], h["n_user"], h["n_assistant"], h["n_tool_calls"],
         h["tokens_in"], h["tokens_out"], h["tokens_cache_read"], h["tokens_cache_write"], h["tokens_thinking"],
         h["latency_ms"], h["error_429_count"], h["error_count"], int(s.partial), content_hash, md_path))
    for m in s.messages:
        body = message_body(m)
        cur = con.execute(
            """INSERT INTO messages (gid, seq, role, ts, model, n_tool_calls, tool_names, tokens_in, tokens_out,
               tokens_cache_read, tokens_cache_write, tokens_thinking, latency_ms, status, body)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (s.gid, m.seq, m.role, m.ts, m.model, len(m.tool_calls),
             ",".join(tc.name for tc in m.tool_calls) or m.tool_name, m.tokens_in, m.tokens_out,
             m.tokens_cache_read, m.tokens_cache_write, m.tokens_thinking, m.latency_ms, m.status, body))
        rid = cur.lastrowid
        if body:
            con.execute("INSERT INTO messages_fts(rowid, body) VALUES (?, ?)", (rid, body))
            con.execute("INSERT INTO messages_tri(rowid, body) VALUES (?, ?)", (rid, body))


def known_hashes(con: sqlite3.Connection) -> dict[str, str]:
    return dict(con.execute("SELECT gid, content_hash FROM sessions"))


# ------------------------------------------------------------------ search
def _quote_terms(q: str) -> str:
    return " ".join('"' + t.replace('"', '""') + '"' for t in q.split())


def _snippet(body: str, terms: list[str], width: int = 80) -> str:
    low = body.lower()
    pos = min((low.find(t.lower()) for t in terms if low.find(t.lower()) >= 0), default=0)
    start = max(0, pos - width // 2)
    s = body[start:start + width * 2].replace("\n", " ")
    for t in terms:
        s = re.sub(re.escape(t), lambda m: f"[{m.group(0)}]", s, flags=re.I)
    return ("…" if start else "") + s + "…"


def search(con: sqlite3.Connection, query: str, limit: int = 20, tool: str | None = None,
           engine: str = "auto", roles: tuple[str, ...] = ("user", "assistant")) -> tuple[str, list[dict]]:
    terms = query.split()
    if not terms:
        return "none", []
    if engine == "auto":
        if CJK.search(query):
            engine = "trigram" if all(len(t) >= 3 for t in terms) else "like"
        else:
            engine = "fts"
    where_tool = " AND s.tool = ?" if tool else ""
    role_sql = " AND m.role IN (%s)" % ",".join("?" * len(roles)) if roles else ""
    params_tail = ([tool] if tool else []) + list(roles)
    rows = []
    if engine in ("fts", "trigram"):
        table = "messages_fts" if engine == "fts" else "messages_tri"
        sql = f"""SELECT m.gid, s.tool, s.title, m.ts, m.role, snippet({table}, 0, '[', ']', '…', 16), bm25({table})
                  FROM {table} JOIN messages m ON m.id = {table}.rowid JOIN sessions s ON s.gid = m.gid
                  WHERE {table} MATCH ? {where_tool} {role_sql}
                  ORDER BY bm25({table}) LIMIT ?"""
        try:
            rows = con.execute(sql, [query] + params_tail + [limit]).fetchall()
        except sqlite3.OperationalError:  # not valid FTS5 syntax: search the words literally
            # a second failure is a real one (e.g. unreadable index); "no hits" would be a wrong answer
            rows = con.execute(sql, [_quote_terms(query)] + params_tail + [limit]).fetchall()
    else:
        cond = " AND ".join("m.body LIKE ?" for _ in terms)
        sql = f"""SELECT m.gid, s.tool, s.title, m.ts, m.role, m.body, 0 FROM messages m JOIN sessions s ON s.gid = m.gid
                  WHERE {cond} {where_tool} {role_sql} ORDER BY m.ts DESC LIMIT ?"""
        rows = [(g, t, ti, ts, r, _snippet(b, terms), sc) for g, t, ti, ts, r, b, sc in
                con.execute(sql, [f"%{t}%" for t in terms] + params_tail + [limit]).fetchall()]
    return engine, [dict(zip(("gid", "tool", "title", "ts", "role", "snippet", "score"), r)) for r in rows]
