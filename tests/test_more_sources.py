import unittest

from helpers import *  # noqa: F401,F403
from session_archiver.adapters.claude_extra import ClaudeDesktopAdapter, ClaudeHistoryAdapter
from session_archiver.adapters.copilot import CopilotAdapter


def req(i, text):
    return {"requestId": i, "timestamp": 1764583200000, "message": {"text": text}, "modelId": "copilot/gpt-x",
            "response": [{"value": "see "}, {"kind": "inlineReference", "name": "a.py"},
                         {"kind": "toolInvocationSerialized", "toolId": "run", "invocationMessage": "ls"}]}


class MoreSources(unittest.TestCase):
    def setUp(self):
        self.root = tmpdir()

    def load(self, ad):
        return {s.gid: s for u in ad.units() for s in u.load()}

    def test_copilot_json_and_mutation_log(self):
        w = self.root / "workspaceStorage" / "h"
        (w / "chatSessions").mkdir(parents=True)
        (w / "workspace.json").write_text('{"folder": "file:///U/my%20proj"}')
        (w / "chatSessions" / "a.json").write_text(json.dumps({"customTitle": "A", "requests": [req("1", "hi")]}))
        (w / "chatSessions" / "b.json").write_text(json.dumps({"requests": [req("1", "old copy")]}))
        (w / "chatSessions" / "empty.json").write_text('{"requests": []}')
        write_jsonl(w / "chatSessions" / "b.jsonl", [
            {"kind": 0, "v": {"requests": []}}, {"kind": 1, "k": ["customTitle"], "v": "B"},
            {"kind": 2, "k": ["requests"], "v": [req("1", "one"), req("2", "dropped")]},
            {"kind": 2, "k": ["requests"], "i": 1, "v": [req("3", "three")]},
            {"kind": 2, "k": ["requests", 1, "response"], "v": [{"value": " tail"}]}])
        got = self.load(CopilotAdapter(make_cfg(self.root, copilot=self.root)))
        self.assertEqual(set(got), {"copilot:a", "copilot:b"})
        a, b = got["copilot:a"], got["copilot:b"]
        self.assertEqual((a.title, a.cwd, a.messages[1].text, a.messages[1].model), ("A", "/U/my proj", "see a.py", "gpt-x"))
        self.assertEqual(a.messages[1].tool_calls[0].name, "run")
        self.assertEqual([m.text for m in b.messages], ["one", "see a.py", "three", "see a.py tail"])

    def test_desktop_uses_selected_folder(self):
        self.root = self.root / ".claude" / "app"  # a `.claude` above the source must not confuse it
        box = self.root / "o" / "p" / "local_1"
        rows = [{"type": "user", "cwd": "/sessions/vm", "timestamp": "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "hi"}}]
        write_jsonl(box / ".claude" / "projects" / "x" / "s1.jsonl", rows)
        write_jsonl(box / ".claude" / "projects" / "x" / "s1" / "subagents" / "g.jsonl", rows)
        (box.parent / "local_1.json").write_text(json.dumps({"title": "T", "userSelectedFolders": ["/U/f"]}))
        items = ClaudeDesktopAdapter(make_cfg(self.root, **{"claude-desktop": self.root})).backup_items()
        self.assertEqual([i.rel for i in items], ["local_1/s1.jsonl", "local_1/s1/g.jsonl"])
        got = self.load(ClaudeDesktopAdapter(make_cfg(self.root, **{"claude-desktop": self.root})))
        self.assertEqual((got["claude-desktop:s1"].title, got["claude-desktop:s1"].cwd), ("T", "/U/f"))
        self.assertEqual(got["claude-desktop:s1/g"].parent_id, "claude-desktop:s1")

    def test_history_only_for_deleted_transcripts(self):
        write_jsonl(self.root / "projects" / "p" / "live.jsonl", [])
        write_jsonl(self.root / "history.jsonl", [
            {"sessionId": "live", "display": "x", "timestamp": 1764583200000, "project": "/U/a"},
            {"sessionId": "gone", "display": "fix it", "timestamp": 1764583200000, "project": "/U/a",
             "pastedContents": {"1": {"content": "log"}}}])
        got = self.load(ClaudeHistoryAdapter(make_cfg(self.root, **{"claude-history": self.root})))
        self.assertEqual(set(got), {"claude-history:gone"})
        s = got["claude-history:gone"]
        self.assertTrue(s.partial and "log" in s.messages[0].text and s.cwd == "/U/a")


if __name__ == "__main__":
    unittest.main()
