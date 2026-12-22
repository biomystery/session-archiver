"""Configuration: ~/.config/session-archiver/config.toml (stdlib tomllib)."""
from __future__ import annotations

import os
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path(os.environ.get(
    "SESSION_ARCHIVER_CONFIG", "~/.config/session-archiver/config.toml")).expanduser()

DEFAULT_SOURCES = {
    "claude": "~/.claude",
    "codex": "~/.codex",
    "antigravity": "~/.gemini/antigravity-cli",
    "cursor-cli": "~/.cursor",
    "cursor-ide": "~/Library/Application Support/Cursor/User",
    "copilot": "~/Library/Application Support/Code/User",
    "claude-desktop": "~/Library/Application Support/Claude/local-agent-mode-sessions",
    "claude-history": "~/.claude",
}

EXAMPLE_CONFIG = """\
# session-archiver config
machine = "{machine}"          # short, stable machine id (e.g. my-laptop, my-desktop)
profile = "{profile}"          # keeps archives separated; [route] uses personal | work

[paths]
onedrive = "{onedrive}"   # raw/ norm/ index/ cold storage ("" to disable)
local    = "~/.local/share/session-archiver" # local index + state
archive_repo = "{archive_repo}" # redacted Markdown git repo ("" to disable)

[options]
keep_raw = {keep_raw}                # Tier 0 raw backup (unredacted!); default: on for a local archive folder, OFF when the archive folder syncs to a cloud provider
normalize_home = true         # rewrite $HOME to ~ in norm + Markdown
thinking_md_cap = 4000        # chars of thinking shown in Markdown <details>
tools = ["claude", "codex", "antigravity", "cursor-cli", "cursor-ide", "copilot", "claude-desktop", "claude-history"]

[redact]
extra_terms = []              # literals always redacted, e.g. your account handle / username

# [sources]                   # override tool data roots if non-standard
# claude = "~/.claude"
"""


@dataclass
class Config:
    machine: str
    profile: str
    onedrive: Path | None
    local: Path
    archive_repo: Path | None
    keep_raw: bool = True
    normalize_home: bool = True
    thinking_md_cap: int = 4000
    tools: list[str] = field(default_factory=lambda: list(DEFAULT_SOURCES))
    sources: dict[str, Path] = field(default_factory=dict)
    extra_terms: list[str] = field(default_factory=list)
    home: Path = field(default_factory=Path.home)
    path: Path | None = None
    route: dict | None = None  # [route]: see route.py; None = no table = no routing
    router: object = field(default=None, repr=False)  # built once per process

    # ---- derived locations ------------------------------------------------
    @property
    def raw_dir(self) -> Path | None:
        if not self.keep_raw:
            return None
        return self.onedrive / "raw" / self.profile / self.machine if self.onedrive else None

    @property
    def norm_root(self) -> Path:
        """norm/ lives on OneDrive when configured (shared across machines), else locally."""
        base = self.onedrive if self.onedrive else self.local
        return base / "norm" / self.profile

    @property
    def norm_dir(self) -> Path:
        return self.norm_root / self.machine

    @property
    def index_db(self) -> Path:
        return self.local / "index" / "sessions.db"

    @property
    def onedrive_index_db(self) -> Path | None:
        return self.onedrive / "index" / self.profile / f"{self.machine}.sessions.db" if self.onedrive else None

    @property
    def state_dir(self) -> Path:
        return self.local / "state"

    def source(self, tool: str) -> Path:
        return self.sources.get(tool) or Path(DEFAULT_SOURCES[tool]).expanduser()


CLOUD_DIRS = [
    "~/OneDrive",
    "~/Library/CloudStorage",          # OneDrive / Google Drive on macOS (matched by prefix below)
    "~/Library/Mobile Documents/com~apple~CloudDocs",  # iCloud Drive
    "~/Dropbox",
    "~/Google Drive",
]


def detect_archive_base(home: Path | None = None) -> Path:
    """Where raw/norm/index live when the user did not choose: a synced cloud
    folder if one exists, else ~/AI-Session-Archive. Never forces a choice."""
    home = home or Path.home()
    for cand in ("OneDrive", "Dropbox", "Google Drive"):
        if (home / cand).is_dir():
            return home / cand / "AI-Session-Archive"
    cloud_storage = home / "Library" / "CloudStorage"
    if cloud_storage.is_dir():
        for child in sorted(cloud_storage.iterdir()):
            if child.is_dir() and child.name.startswith(("OneDrive", "GoogleDrive", "Dropbox")):
                return child / "AI-Session-Archive"
    icloud = home / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
    if icloud.is_dir():
        return icloud / "AI-Session-Archive"
    return home / "AI-Session-Archive"


def is_cloud_path(path: Path | None, home: Path | None = None) -> bool:
    """True if path sits inside a synced cloud folder (OneDrive / Dropbox /
    Google Drive / iCloud). Raw is unredacted, so it must never land in one
    by default."""
    if path is None:
        return False
    home = home or Path.home()
    try:
        rel = path.expanduser().relative_to(home)
    except ValueError:
        return False
    parts = rel.parts
    if not parts:
        return False
    if parts[0] in ("OneDrive", "Dropbox", "Google Drive"):
        return True
    if parts[:2] == ("Library", "CloudStorage"):
        return True
    if parts[:3] == ("Library", "Mobile Documents", "com~apple~CloudDocs"):
        return True
    return False


def default_machine() -> str:
    return socket.gethostname().split(".")[0].lower() or "my-machine"


def _p(v: str | None) -> Path | None:
    return Path(v).expanduser() if v else None


def load(path: Path | None = None) -> Config:
    path = path or DEFAULT_CONFIG_PATH
    data: dict = {}
    if path.exists():
        data = tomllib.loads(path.read_text())
    paths = data.get("paths", {})
    opts = data.get("options", {})
    auto_detected = "onedrive" not in paths
    onedrive = detect_archive_base() if auto_detected else _p(paths["onedrive"])
    profile = data.get("profile", "personal")
    cfg = Config(
        machine=data.get("machine") or default_machine(),
        profile=profile,
        # Missing key = zero-config default (auto-detected cloud folder or
        # ~/AI-Session-Archive). Explicit "" still disables, as before.
        onedrive=onedrive,
        local=_p(paths.get("local", "~/.local/share/session-archiver")),
        archive_repo=(_p(paths["archive_repo"]) if "archive_repo" in paths
                      else Path(f"~/session-archive-{profile}").expanduser()),
        # Raw is unredacted: when the archive folder was auto-detected as a
        # synced cloud folder, raw defaults OFF (opt-in). An explicitly
        # configured folder (existing configs) keeps the old default; init
        # writes keep_raw explicitly for new setups.
        keep_raw=(bool(opts["keep_raw"]) if "keep_raw" in opts
                  else not (auto_detected and is_cloud_path(onedrive))),
        normalize_home=opts.get("normalize_home", True),
        thinking_md_cap=int(opts.get("thinking_md_cap", 4000)),
        tools=list(opts.get("tools", list(DEFAULT_SOURCES))),
        sources={k: Path(v).expanduser() for k, v in data.get("sources", {}).items()},
        extra_terms=list(data.get("redact", {}).get("extra_terms", [])),
        path=path if path.exists() else None,
        route=dict(data["route"]) if "route" in data else None,
    )
    from .redact import set_extra_terms
    set_extra_terms(cfg.extra_terms)
    return cfg
