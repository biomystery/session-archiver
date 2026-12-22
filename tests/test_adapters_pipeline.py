"""Adapter fixtures + end-to-end pipeline (backup, sync idempotency, audit)."""
import contextlib
import io
import json
import sqlite3
import unittest
from pathlib import Path

from helpers import *  # noqa: F401,F403
from session_archiver.adapters import ADAPTERS
from session_archiver.adapters.antigravity import AntigravityAdapter
from session_archiver.adapters.base import BackupItem
from session_archiver.adapters.cursor import parse_cursor_ts
from session_archiver.audit import run_audit
from session_archiver.backup import BackupRefused, check_allowed, run_backup
from session_archiver.cli import main
from session_archiver.sync import run_sync


def build_fixture_home(root: Path) -> dict:
    # ---- Claude Code
    claude = root / ".claude"
    write_jsonl(claude / "projects" / "-Users-tester-code" / "c1.jsonl", [
        {"type": "user", "timestamp": "2026-12-01T10:00:00.000Z", "cwd": "/Users/tester/code",
         "message": {"role": "user", "content": "hello, my email is someone.private@gmail.com"}},
        {"type": "assistant", "timestamp": "2026-12-01T10:00:03.500Z", "message": {
            "id": "msg_1", "model": "claude-opus-5-5", "content": [{"type": "thinking", "thinking": "hmm"}],
            "usage": {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 100,
                      "cache_creation_input_tokens": 10, "output_tokens_details": {"thinking_tokens": 3}}}},
        {"type": "assistant", "timestamp": "2026-12-01T10:00:04.000Z", "message": {
            "id": "msg_1", "model": "claude-opus-5-5",
            "content": [{"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "ls"}}],
            "usage": {"input_tokens": 5, "output_tokens": 7}}},
        {"type": "user", "timestamp": "2026-12-01T10:00:05Z", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu1", "content": "a.txt\nb.txt"}]}},
        {"type": "assistant", "timestamp": "2026-12-01T10:00:09Z", "isApiErrorMessage": True, "apiErrorStatus": 429,
         "message": {"id": "e1", "model": "<synthetic>", "content": [{"type": "text", "text": "limit hit"}]}},
        {"type": "ai-title", "aiTitle": "List files"},
    ])
    (claude / "settings.json").write_text('{"x": 1}')
    # ---- Antigravity
    ag = root / ".gemini" / "antigravity-cli"
    write_jsonl(ag / "brain" / "cid1" / ".system_generated" / "logs" / "transcript_full.jsonl", [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": "2026-12-18T19:00:00Z",
         "content": "<USER_REQUEST>\n检查配额\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": "2026-12-18T19:00:04Z", "model": "gemini-4-hydrogen-high", "input_tokens": 100,
         "cache_read_tokens": 50, "output_tokens": 20, "thinking": "plan",
         "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}]},
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "ERROR", "created_at": "2026-12-18T19:00:05Z",
         "content": "", "error": "RESOURCE_EXHAUSTED (code 429): Individual quota reached."},
    ])
    # model backfill: cid2 records model + placeholder (learn map); cid3 omits model (fill from gen_metadata)
    from test_protobuf_sqlite import field as pbf
    for cid, model in (("cid2", "gemini-x-high"), ("cid3", None)):
        step = {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-11-01T10:00:01Z", "input_tokens": 1, "output_tokens": 1}
        if model:
            step["model"] = model
        write_jsonl(ag / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl", [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
             "created_at": "2026-11-01T10:00:00Z", "content": "<USER_REQUEST>hi</USER_REQUEST>"}, step])
        (ag / "conversations").mkdir(parents=True, exist_ok=True)
        cdb = sqlite3.connect(str(ag / "conversations" / f"{cid}.db"))
        cdb.execute("create table gen_metadata (idx integer primary key, data blob, size integer)")
        blob = pbf(3, 2, pbf(1, 2, b"MODEL_PLACEHOLDER_M999") + pbf(2, 2, b"gemini-x-n"))
        cdb.execute("insert into gen_metadata values (0, ?, 0)", (blob,))
        cdb.commit()
        cdb.close()
    (ag / "log").mkdir(parents=True)
    # agy logs use *local* time: render 2026-12-18T19:10:19Z in the local zone
    from datetime import datetime, timezone
    loc = datetime(2026, 12, 18, 19, 10, 19, tzinfo=timezone.utc).astimezone()
    stamp = loc.strftime("%m%d %H:%M:%S")
    (ag / "log" / f"cli-{loc.strftime('%Y%m%d')}_000000.log").write_text(
        "I1218 19:10:00.000000  1 x.go:1] fine\n"
        f"E{stamp}.911064  109306 errorreport.go:287] agent executor error: generating and executing: transport "
        "error (ResourceExhausted, HTTP 429): Individual quota reached.\n"
        f"E{stamp}.913742  109306 errorreport.go:287] generating and executing: transport error "
        "(ResourceExhausted, HTTP 429): duplicate line, not counted\n")
    (ag / "settings.json").write_text("{}")
    # ---- Cursor CLI store.db
    from test_protobuf_sqlite import field
    cur = root / ".cursor"
    chat = cur / "chats" / "wshash" / "agent-1"
    chat.mkdir(parents=True)
    import hashlib
    m1 = json.dumps({"role": "user", "content": [{"type": "text", "text":
                     "<timestamp>Thursday, Nov 12, 2026, 3:52 PM (UTC-8)</timestamp>\n<user_query>\nfix it\n</user_query>"}]}).encode()
    m2 = json.dumps({"role": "assistant", "content": [
        {"type": "reasoning", "text": "", "providerOptions": {"cursor": {"modelName": "cursor-grok-4.5-high"}}},
        {"type": "text", "text": "fixed"}, {"type": "tool-call", "toolName": "Shell", "args": {"command": "ls"}}]}).encode()
    ids = [hashlib.sha256(m).digest() for m in (m1, m2)]
    root_blob = b"".join(field(1, 2, i) for i in ids) + field(9, 2, b"file:///Users/tester")
    rid = hashlib.sha256(root_blob).hexdigest()
    db = sqlite3.connect(str(chat / "store.db"))
    db.execute("create table blobs (id text primary key, data blob)")
    db.execute("create table meta (key text primary key, value text)")
    for i, m in zip(ids, (m1, m2)):
        db.execute("insert into blobs values (?, ?)", (i.hex(), m))
    db.execute("insert into blobs values (?, ?)", (rid, root_blob))
    meta = {"agentId": "agent-1", "latestRootBlobId": rid, "name": "Fix it", "createdAt": 1794427798708,
            "lastUsedModel": "default", "blobEncryptionKey": "deadbeef" * 8}
    db.execute("insert into meta values ('0', ?)", (json.dumps(meta).encode().hex(),))
    db.commit()
    db.close()
    (cur / "cli-config.json").write_text("{}")
    return {"claude": claude, "antigravity": ag, "cursor-cli": cur, "codex": root / ".codex",
            "cursor-ide": root / "CursorUser"}


class AdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tmpdir()
        cls.sources = build_fixture_home(cls.root)
        cls.cfg = make_cfg(cls.root, **cls.sources)

    def test_claude(self):
        [u] = ADAPTERS["claude"](self.cfg).units()
        [s] = u.load()
        self.assertEqual(s.title, "List files")
        roles = [m.role for m in s.messages]
        self.assertEqual(roles, ["user", "assistant", "tool", "assistant"])
        a = s.messages[1]
        self.assertEqual((a.model, a.tokens_in, a.tokens_out, a.tokens_cache_read, a.tokens_thinking), ("claude-opus-5-5", 5, 7, 100, 3))
        self.assertEqual(len(a.tool_calls), 1)  # merged streamed rows, usage counted once
        self.assertEqual(a.latency_ms, 3500)
        self.assertEqual(s.messages[2].tool_name, "Bash")
        self.assertEqual(s.messages[3].status, "rate_limited")
        self.assertIsNone(s.messages[3].model)

    def test_antigravity_model_backfill(self):
        ad = AntigravityAdapter(self.cfg)
        self.assertEqual(ad.placeholder_map(), {"MODEL_PLACEHOLDER_M999": "gemini-x-high"})
        [u] = [u for u in ad.units() if u.source_id == "cid3"]
        [s] = u.load()
        self.assertEqual(s.models_used(), ["gemini-x-high"])

    def test_antigravity_with_log_429(self):
        ad = AntigravityAdapter(self.cfg)
        [u] = [u for u in ad.units() if u.source_id == "cid1"]
        [s] = u.load()
        self.assertEqual(s.messages[0].text, "检查配额")
        self.assertEqual(s.messages[1].model, "gemini-4-hydrogen-high")
        self.assertEqual(s.messages[1].latency_ms, 4000)
        m = s.metrics()
        # 1 step-level 429 + 1 log-attributed 429 (19:10:19Z); duplicate log line not counted
        self.assertEqual(m["error_429_count"], 2)
        self.assertEqual(s.models_used(), ["gemini-4-hydrogen-high"])

    def test_cursor_cli(self):
        [u] = ADAPTERS["cursor-cli"](self.cfg).units()
        [s] = u.load()
        self.assertEqual([m.role for m in s.messages], ["user", "assistant"])
        self.assertEqual(s.messages[0].text, "fix it")
        self.assertEqual(s.messages[0].ts, "2026-11-12T23:52:00Z")
        self.assertEqual(s.messages[1].model, "cursor-grok-4.5-high")
        self.assertEqual(s.cwd, "/Users/tester")
        self.assertNotIn("deadbeef", json.dumps(s.to_records()))

    def test_parse_cursor_ts(self):
        self.assertEqual(parse_cursor_ts("Monday, Jan 5, 2026, 12:05 AM (UTC+5:30)"), "2026-01-04T18:35:00Z")

    def test_backup_denylist(self):
        for bad in ("auth.json", "settings.json", "cache/x.json", "log/cli.log", "bin/agy"):
            with self.subTest(bad=bad):
                with self.assertRaises(BackupRefused):
                    check_allowed(BackupItem(self.root / "tool" / bad, bad), self.root / "tool")
        # nested "logs" inside a session dir is allowed (antigravity transcripts)
        ok = "brain/x/.system_generated/logs/transcript_full.jsonl"
        check_allowed(BackupItem(self.root / "tool" / ok, ok), self.root / "tool")


class PipelineTests(unittest.TestCase):
    def test_end_to_end_idempotent_and_clean(self):
        root = tmpdir()
        cfg = make_cfg(root, **build_fixture_home(root))
        rep = run_backup(cfg)
        self.assertEqual(rep.errors, [])
        raw = sorted(str(p.relative_to(cfg.raw_dir)) for p in cfg.raw_dir.rglob("*") if p.is_file())
        self.assertTrue(any(r.endswith("transcript_full.jsonl") for r in raw))
        self.assertTrue(any(r.endswith("store.db") for r in raw))
        for forbidden in ("settings.json", "auth.json", "cli-config.json", ".log"):
            self.assertFalse(any(r.endswith(forbidden) for r in raw), forbidden)
        rep2 = run_backup(cfg)
        self.assertEqual((rep2.copied, rep2.updated), (0, 0))

        r1 = run_sync(cfg)
        self.assertEqual(r1.errors, [])
        self.assertEqual(r1.sessions_written, 5)
        r2 = run_sync(cfg)
        self.assertEqual((r2.parsed, r2.sessions_written, r2.norm_written, r2.md_written, r2.manifest_written),
                         (0, 0, 0, 0, False))
        r3 = run_sync(cfg, force=True)  # forced re-parse still writes no files when content is unchanged
        self.assertEqual((r3.norm_written, r3.md_written, r3.manifest_written), (0, 0, False))

        audit = run_audit(cfg)
        self.assertTrue(audit.ok, audit.leaks)
        self.assertEqual(audit.home_path_hits, 0)
        md = "".join(p.read_text() for p in cfg.archive_repo.rglob("*.md"))
        self.assertIn("[REDACTED:email]", md)
        self.assertNotIn("someone.private", md)
        manifest = (cfg.archive_repo / "manifest.jsonl").read_text().splitlines()
        self.assertEqual(len(manifest), 5)
        self.assertTrue(cfg.onedrive_index_db.exists())

    def test_show_session_from_another_computer(self):
        from types import SimpleNamespace
        from unittest import mock
        from session_archiver import cli
        from session_archiver.sync import reindex_from_norm
        root = tmpdir()
        cfg = make_cfg(root, **build_fixture_home(root))
        run_sync(cfg)
        other = make_cfg(root)  # a second computer: same archive folder, no sessions of its own
        other.machine, other.local, other.archive_repo = "second", root / "local2", root / "repo2"
        self.assertEqual(reindex_from_norm(other), 5)
        gid = json.loads((cfg.archive_repo / "manifest.jsonl").read_text().splitlines()[0])["gid"]
        out = io.StringIO()
        with mock.patch.object(cli, "_cfg", return_value=other), contextlib.redirect_stdout(out):
            rc = cli.cmd_show(SimpleNamespace(gid=gid, path=False))
        self.assertEqual(rc, 0)
        self.assertIn(f'gid: "{gid}"', out.getvalue())

    def test_text_ok_survives_norm_roundtrip(self):
        s = sample_session(texts={"user": "ok"})
        back = Session.from_records(s.to_records())
        self.assertEqual(back.messages[0].text, "ok")
        self.assertNotIn("status", s.messages[0].to_dict())
        self.assertEqual(back.content_hash(), s.content_hash())

    def test_cursor_export_keeps_deleted_rows(self):
        root = tmpdir()
        cfg = make_cfg(root, **{"cursor-ide": root / "User"})
        db = root / "User" / "globalStorage" / "state.vscdb"
        db.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(db)) as c, c:
            c.execute("create table cursorDiskKV (key text primary key, value blob)")
            c.execute("create table ItemTable (key text, value blob)")
            c.executemany("insert into cursorDiskKV values (?, ?)",
                          [("composerData:a", "old"), ("composerData:b", "gone"), ("composerData:c", "blanked"), ("other", "x")])
        self.assertEqual(run_backup(cfg, ["cursor-ide"]).errors, [])
        with contextlib.closing(sqlite3.connect(db)) as c, c:
            c.execute("delete from cursorDiskKV where key='composerData:b'")
            c.execute("update cursorDiskKV set value='new' where key='composerData:a'")
            c.execute("update cursorDiskKV set value=null where key='composerData:c'")
            c.execute("insert into cursorDiskKV values ('bubbleId:a:1', 'hi')")
        rep = run_backup(cfg, ["cursor-ide"])
        self.assertEqual((rep.errors, rep.updated), ([], 1))
        out = cfg.raw_dir / "cursor-ide" / "globalStorage" / "cursorDiskKV.composer-export.db"
        with contextlib.closing(sqlite3.connect(out)) as c:
            self.assertEqual(dict(c.execute("select * from cursorDiskKV")),
                             {"composerData:a": "new", "composerData:b": "gone",
                              "composerData:c": "blanked", "bubbleId:a:1": "hi"})
            self.assertEqual(c.execute("select count(*) from sqlite_master where name='ItemTable'").fetchone()[0], 0)

    def _run_cli(self, onedrive, *flags):
        root = tmpdir()
        write_jsonl(root / "claude" / "projects" / "p" / "c1.jsonl", [
            {"type": "user", "timestamp": "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "hi"}}])
        conf = root / "config.toml"
        conf.write_text(f'''machine = "testbox"
[paths]
onedrive = "{root / "od" if onedrive else ""}"
local = "{root / "local"}"
archive_repo = ""
[options]
tools = ["claude"]
[sources]
claude = "{root / "claude"}"
''')
        with contextlib.redirect_stdout(io.StringIO()):
            rc = main(["--config", str(conf), "run", *flags])
        return rc, root

    def test_run_without_onedrive_succeeds(self):
        rc, root = self._run_cli(False)
        self.assertEqual(rc, 0)
        self.assertTrue((root / "local" / "index" / "sessions.db").exists())

    def test_run_dry_run_writes_nothing(self):
        rc, root = self._run_cli(True, "--dry-run")
        self.assertEqual(rc, 0)
        self.assertFalse((root / "local").exists())
        self.assertFalse((root / "od").exists())


if __name__ == "__main__":
    unittest.main()
