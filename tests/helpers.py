import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from session_archiver.config import Config, DEFAULT_SOURCES  # noqa: E402
from session_archiver.model import Message, Session, ToolCall  # noqa: E402


def tmpdir() -> Path:
    return Path(tempfile.mkdtemp(prefix="sa-test-"))


def make_cfg(root: Path, **sources) -> Config:
    return Config(machine="testbox", profile="personal", onedrive=root / "OneDrive",
                  local=root / "local", archive_repo=root / "repo",
                  # unnamed sources must not fall back to the real home directory
                  sources={k: Path(sources.get(k, root / "no-such-source")) for k in DEFAULT_SOURCES}, home=Path("/Users/tester"))


def write_jsonl(path: Path, rows) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    return path


def sample_session(tool="claude", sid="s1", texts=None) -> Session:
    s = Session(tool=tool, source_id=sid, machine="testbox", profile="personal",
                title="Fix the 配额 quota bug", cwd="/Users/tester/code/secret-project")
    texts = texts or {}
    s.messages = [
        Message(seq=0, role="user", ts="2026-12-01T10:00:00Z",
                text=texts.get("user", "Why does the blog 博客文章 build fail? key sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAA")),
        Message(seq=1, role="assistant", ts="2026-12-01T10:00:05Z", model="claude-opus-5-5",
                text=texts.get("assistant", "Looking at /Users/tester/code/secret-project/main.py now."),
                thinking="secret reasoning " * 400, tool_calls=[ToolCall("Bash", '{"command": "cat ~/.env"}')],
                tokens_in=10, tokens_out=20, tokens_cache_read=1000, tokens_cache_write=50, tokens_thinking=5,
                latency_ms=5000),
        Message(seq=2, role="tool", ts="2026-12-01T10:00:06Z", tool_name="Bash", text="OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"),
        Message(seq=3, role="assistant", ts="2026-12-01T10:01:00Z", model="claude-haiku-5-5", text="Done.",
                tokens_in=3, tokens_out=4, latency_ms=1000),
        Message(seq=4, role="assistant", ts="2026-12-01T10:02:00Z", status="rate_limited",
                text="You've hit your limit", error="429 rate_limit_error"),
    ]
    s.finalize()
    return s
