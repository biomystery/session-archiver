from .antigravity import AntigravityAdapter
from .base import Adapter, BackupItem, Unit
from .claude import ClaudeAdapter
from .claude_extra import ClaudeDesktopAdapter, ClaudeHistoryAdapter
from .codex import CodexAdapter
from .copilot import CopilotAdapter
from .cursor import CursorCliAdapter, CursorIdeAdapter

ADAPTERS = {
    "claude": ClaudeAdapter,
    "codex": CodexAdapter,
    "antigravity": AntigravityAdapter,
    "cursor-cli": CursorCliAdapter,
    "cursor-ide": CursorIdeAdapter,
    "copilot": CopilotAdapter,
    "claude-desktop": ClaudeDesktopAdapter,
    "claude-history": ClaudeHistoryAdapter,
}


def get_adapters(cfg, tools=None):
    names = tools or cfg.tools
    return [ADAPTERS[n](cfg) for n in names if n in ADAPTERS]


__all__ = ["ADAPTERS", "get_adapters", "Adapter", "BackupItem", "Unit"]
