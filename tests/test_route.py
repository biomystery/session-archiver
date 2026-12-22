"""Routing: default-deny split between two profiles."""
import sqlite3
import unittest

from helpers import *  # noqa: F401,F403
from session_archiver.backup import run_backup
from session_archiver.route import Router
from session_archiver.sync import run_sync

ROUTE = {"work_paths": [r"/projects/acme_"], "personal_paths": [r"/notes(/|$)"], "work_terms": [r"\bacme\b"]}


def claude_rows(cwd, text):
    return [{"type": "user", "timestamp": "2026-12-01T10:00:00Z", "cwd": cwd, "message": {"role": "user", "content": text}},
            {"type": "assistant", "timestamp": "2026-12-01T10:00:01Z",
             "message": {"id": "m", "model": "x", "content": [{"type": "text", "text": "ok"}]}}]


class RouteTest(unittest.TestCase):
    def setUp(self):
        self.root = tmpdir()
        c = self.root / ".claude" / "projects" / "p"
        write_jsonl(c / "w.jsonl", claude_rows("/U/projects/acme_app", "schema"))
        write_jsonl(c / "p.jsonl", claude_rows("/U/notes", "dinner plan"))
        write_jsonl(c / "mix.jsonl", claude_rows("/U/notes", "Acme release plan"))
        write_jsonl(c / "none.jsonl", claude_rows("", "hello"))
        write_jsonl(c / "mix" / "subagents" / "a.jsonl", claude_rows("/U/notes", "harmless"))
        write_jsonl(c / "p" / "subagents" / "b.jsonl", claude_rows("/U/notes", "acme"))
        write_jsonl(c / "p" / "subagents" / "ok.jsonl", claude_rows("/U/notes", "fine"))
        g = self.root / "cursor" / "globalStorage"
        g.mkdir(parents=True)
        db = sqlite3.connect(str(g / "state.vscdb"))
        db.execute("create table cursorDiskKV (key text primary key, value blob)")
        db.execute("create table ItemTable (key text primary key, value blob)")
        for cid in ("one", "two"):
            db.execute("insert into cursorDiskKV values (?,?)", (f"composerData:{cid}", json.dumps(
                {"name": cid, "fullConversationHeadersOnly": [{"bubbleId": "b"}]})))
            db.execute("insert into cursorDiskKV values (?,?)", (f"bubbleId:{cid}:b", json.dumps({"type": 1, "text": cid})))
        db.commit()
        db.close()

    def cfg(self, profile, decisions=None):
        cfg = make_cfg(self.root / profile, claude=self.root / ".claude", codex=self.root / "x",
                       antigravity=self.root / "x", **{"cursor-cli": self.root / "x", "cursor-ide": self.root / "cursor"})
        dec = self.root / "decisions.json"
        dec.write_text(json.dumps(decisions or {}))
        cfg.profile, cfg.route = profile, dict(ROUTE, decisions=str(dec))
        return cfg

    def test_classification(self):
        r = {g: x.profile for g, x in Router(self.cfg("work")).build().routes.items()}
        self.assertEqual(r, {"claude:w": "work", "claude:p": "personal", "claude:mix": "hold", "claude:none": "hold",
                             "claude:mix/a": "hold", "claude:p/b": "hold", "claude:p/ok": "personal",
                             "cursor-ide:one": "hold", "cursor-ide:two": "hold"})

    def test_work_signal_only_in_raw_file_is_held(self):
        rows = claude_rows("/U/notes", "dinner")
        rows.append({"type": "attachment", "note": "acme"})  # not part of the parsed transcript
        write_jsonl(self.root / ".claude" / "projects" / "p" / "p.jsonl", rows)
        r = Router(self.cfg("personal")).build().routes
        self.assertEqual((r["claude:p"].profile, r["claude:p/ok"].profile), ("hold", "hold"))

    def test_empty_table_holds_everything_and_typos_are_refused(self):
        cfg = self.cfg("personal")
        cfg.route = {}
        self.assertEqual({r.profile for r in Router(cfg).build().routes.values()}, {"hold"})
        self.assertEqual(run_sync(cfg).sessions_written, 0)
        cfg.route = {"work_term": ["acme"]}
        with self.assertRaises(ValueError):
            Router(cfg)

    def test_config_distinguishes_missing_and_empty_table(self):
        from session_archiver.config import load
        f = self.root / "c.toml"
        f.write_text('profile = "work"\n')
        self.assertIsNone(load(f).route)
        f.write_text('profile = "work"\n[route]\n')
        self.assertEqual(load(f).route, {})

    def test_unparseable_session_is_reported(self):
        from unittest import mock
        from session_archiver.adapters.claude import ClaudeAdapter
        with mock.patch.object(ClaudeAdapter, "parse", side_effect=ValueError("boom")):
            rep = run_sync(self.cfg("work"))
        self.assertTrue(rep.errors and "boom" in rep.errors[0])

    def test_each_profile_only_stores_its_own(self):
        for prof, want in (("work", {"w"}), ("personal", {"p", "ok"})):
            cfg = self.cfg(prof)
            self.assertEqual(run_backup(cfg).errors, [])
            self.assertEqual(run_sync(cfg).errors, [])
            self.assertEqual({p.stem for p in cfg.raw_dir.rglob("*.jsonl")}, want)
            self.assertEqual({p.name.split(".")[0].split("__")[-1] for p in cfg.norm_dir.rglob("*.gz")}, want)
            self.assertEqual(len(list((cfg.archive_repo / "sessions").rglob("*.md"))), len(want))

    def test_cursor_export_is_filtered_and_follows_decisions(self):
        cfg = self.cfg("personal", {"cursor-ide:one": "personal", "cursor-ide:two": "work"})
        run_backup(cfg)
        db = next(cfg.raw_dir.rglob("*composer-export.db"))
        keys = {k for k, in sqlite3.connect(str(db)).execute("select key from cursorDiskKV")}
        self.assertEqual(keys, {"composerData:one", "bubbleId:one:b"})

    def test_review_roundtrip(self):
        import csv
        r = Router(self.cfg("work")).build()
        f = self.root / "r.csv"
        self.assertEqual(r.write_review(f), 6)
        with open(f, encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        for x in rows:
            x["decision"] = "work" if x["gid"] == "claude:mix" else ""
        with open(f, "w", newline="") as fh:
            w = csv.DictWriter(fh, rows[0].keys())
            w.writeheader()
            w.writerows(rows)
        r.apply_review(f)
        again = Router(r.cfg).build().routes
        self.assertEqual((again["claude:mix"].profile, again["claude:mix/a"].profile), ("work", "work"))


if __name__ == "__main__":
    unittest.main()
