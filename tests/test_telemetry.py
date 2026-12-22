import csv
import io
import json
import unittest

from helpers import *  # noqa: F401,F403
from session_archiver import index as idx
from session_archiver.telemetry import TelemetryViolation, build, to_csv, validate

SECRET_PHRASES = ["博客文章", "secret-project", "main.py", "cat ~/.env", "sk-ant", "OPENAI_API_KEY",
                  "Done.", "Fix the", "You've hit", "secret reasoning", "/Users/tester", "Bash", "s1", "s2"]


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.con = idx.connect(tmpdir() / "t.db")
        for s in (sample_session(sid="s1"), sample_session(tool="antigravity", sid="s2")):
            idx.upsert_session(self.con, s, s.content_hash(), "sessions/x.md")
        self.con.commit()

    def test_zero_text_json(self):
        obj = build(self.con, unattributed_429=["2026-12-18T19:13:19Z"])
        blob = json.dumps(obj, ensure_ascii=False)
        for p in SECRET_PHRASES:
            self.assertNotIn(p, blob, f"leaked {p!r}")
        s = obj["sessions"][0]
        self.assertEqual(len(s["session_hash"]), 64)
        self.assertEqual(s["models_used"], ["claude-opus-5-5", "claude-haiku-5-5"])
        self.assertTrue(any(st["is_429"] for st in s["steps"]))
        self.assertEqual(obj["unattributed_429_events"], ["2026-12-18T19:13:19Z"])

    def test_tool_alias_and_filters(self):
        obj = build(self.con, tool="agy", since="2026-11-01")
        self.assertEqual([s["tool"] for s in obj["sessions"]], ["antigravity"])
        self.assertEqual(build(self.con, tool="claude", since="2027-01-01")["n_sessions"], 0)
        with self.assertRaises(ValueError):
            build(self.con, tool="notatool")

    def test_csv(self):
        rows = list(csv.DictReader(io.StringIO(to_csv(build(self.con)))))
        self.assertEqual(len(rows), 2)
        self.assertNotIn("steps", rows[0])
        for p in SECRET_PHRASES:
            self.assertNotIn(p, json.dumps(rows))

    def test_validator_rejects_text(self):
        good = build(self.con)
        bad = json.loads(json.dumps(good))
        bad["sessions"][0]["title"] = "Fix the bug"
        with self.assertRaises(TelemetryViolation):
            validate(bad)
        bad = json.loads(json.dumps(good))
        bad["sessions"][0]["primary_model"] = "please fix my code in main.py"
        with self.assertRaises(TelemetryViolation):
            validate(bad)
        bad = json.loads(json.dumps(good))
        bad["sessions"][0]["steps"][0]["text"] = "hello"
        with self.assertRaises(TelemetryViolation):
            validate(bad)


if __name__ == "__main__":
    unittest.main()
