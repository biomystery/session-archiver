import json
import os
import sqlite3
import unittest

from helpers import *  # noqa: F401,F403
from session_archiver import index as idx
from session_archiver.model import Session
from session_archiver.redact import HomeNormalizer
from session_archiver.render_md import md_relpath, render
from session_archiver.sync import norm_bytes, scrub_session


class MarkdownTests(unittest.TestCase):
    def test_deterministic_and_capped(self):
        a = render(sample_session())
        b = render(sample_session())
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("---\ngid: \"claude:s1\"\n"))
        self.assertIn("<details><summary>Thinking</summary>", a)
        # thinking capped at 4000 chars (+ truncation marker)
        think = a.split("<details><summary>Thinking</summary>\n\n", 1)[1].split("\n\n</details>", 1)[0]
        self.assertLessEqual(len(think), 4000 + 60)
        self.assertIn("[truncated", think)
        self.assertIn("rate-limited (429)", a)
        self.assertIn('models_used: ["claude-opus-5-5", "claude-haiku-5-5"]', a)

    def test_fence_escapes_backticks(self):
        s = sample_session(texts={"user": "x"})
        s.messages[2].text = "```\nnested fence\n```"
        out = render(s)
        self.assertIn("````text\n```\nnested fence\n```\n````", out)

    def test_path_stable_and_safe(self):
        s = sample_session(sid="-Users-x/agent-a6d6a698dc6c71f6f")
        p = md_relpath(s)
        self.assertEqual(p, "sessions/testbox/claude/2026/12/2026-12-01-fix-the-quota-bug-a6d6a698.md")

    def test_norm_roundtrip_and_gzip_deterministic(self):
        s = sample_session()
        self.assertEqual(norm_bytes(s), norm_bytes(sample_session()))
        import gzip
        recs = [json.loads(x) for x in gzip.decompress(norm_bytes(s)).decode().splitlines()]
        s2 = Session.from_records(recs)
        self.assertEqual(s2.content_hash(), s.content_hash())

    def test_scrub_session_redacts_everything(self):
        s = scrub_session(sample_session(), HomeNormalizer("/Users/tester"))
        blob = json.dumps(s.to_records(), ensure_ascii=False)
        self.assertNotIn("sk-ant-api03", blob)
        self.assertNotIn("sk-proj-", blob)
        self.assertNotIn("/Users/tester", blob)
        self.assertIn("~/code/secret-project", blob)


class ModelTrackingTests(unittest.TestCase):
    def test_two_level_models(self):
        s = sample_session()
        self.assertEqual(s.primary_model(), "claude-opus-5-5")  # tie broken by first appearance
        self.assertEqual(s.models_used(), ["claude-opus-5-5", "claude-haiku-5-5"])
        m = s.metrics()
        self.assertEqual(m["error_429_count"], 1)
        self.assertEqual(m["tokens_cache_read"], 1000)
        self.assertEqual(m["latency_ms"], 3000)  # median of 5000, 1000

    def test_session_level_only_model(self):
        s = Session(tool="cursor-cli", source_id="x", session_model="gpt-5")
        self.assertEqual(s.models_used(), ["gpt-5"])
        self.assertEqual(s.primary_model(), "gpt-5")


class IndexSearchTests(unittest.TestCase):
    def setUp(self):
        self.con = idx.connect(tmpdir() / "s.db")
        s1 = sample_session(sid="s1")
        s2 = sample_session(tool="antigravity", sid="s2",
                            texts={"user": "请帮我检查 Antigravity 配额 是否用完", "assistant": "Quota resets in 2 hours"})
        for s in (s1, s2):
            idx.upsert_session(self.con, s, s.content_hash(), None)
        self.con.commit()

    def test_english_unicode61(self):
        eng, hits = idx.search(self.con, "Antigravity")
        self.assertEqual(eng, "fts")
        self.assertEqual({h["gid"] for h in hits}, {"antigravity:s2"})

    def test_cjk_trigram_long_term(self):
        eng, hits = idx.search(self.con, "博客文章")
        self.assertEqual(eng, "trigram")
        self.assertEqual({h["gid"] for h in hits}, {"claude:s1"})

    def test_cjk_short_term_like_fallback(self):
        eng, hits = idx.search(self.con, "配额")
        self.assertEqual(eng, "like")
        self.assertIn("antigravity:s2", {h["gid"] for h in hits})
        eng, _ = idx.search(self.con, "配额", engine="fts")  # unicode61 treats CJK runs as one token
        self.assertEqual(eng, "fts")

    def test_search_in_read_only_folder(self):
        d = tmpdir()
        con = idx.connect(d / "s.db")
        idx.upsert_session(con, sample_session(sid="s1"), "h", None)
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        os.chmod(d / "s.db", 0o444)
        os.chmod(d, 0o555)
        try:
            ro = idx.connect_read(d / "s.db")
            for q in ("blog", "博客", "博客文章"):
                self.assertTrue(idx.search(ro, q)[1], q)
            ro.close()
        finally:
            os.chmod(d, 0o755)

    def test_unreadable_index_is_an_error_not_zero_hits(self):
        con = sqlite3.connect(":memory:")  # no tables
        with self.assertRaises(sqlite3.OperationalError):
            idx.search(con, "quota")
        with self.assertRaises(FileNotFoundError):
            idx.connect_read(tmpdir() / "missing.db")

    def test_tool_filter_and_reupsert(self):
        _, hits = idx.search(self.con, "quota", tool="claude")
        self.assertTrue(all(h["tool"] == "claude" for h in hits))
        s = sample_session(sid="s1", texts={"user": "completely different words zebra"})
        idx.upsert_session(self.con, s, s.content_hash(), None)
        self.con.commit()
        self.assertEqual(idx.search(self.con, "博客文章")[1], [])
        self.assertEqual(len(idx.search(self.con, "zebra")[1]), 1)
        # FTS stays consistent with the external content table
        self.con.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
        self.con.execute("INSERT INTO messages_tri(messages_tri) VALUES('integrity-check')")

    def test_fts_syntax_fallback(self):
        eng, hits = idx.search(self.con, 'quota "unbalanced')
        self.assertEqual(eng, "fts")  # no exception


if __name__ == "__main__":
    unittest.main()
