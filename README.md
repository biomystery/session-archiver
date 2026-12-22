# session-archiver

![session-archiver banner](assets/banner.png)

> Read the story behind it: [Your coding agents can delete your history. Keep your own copy.](https://biomystery.github.io/blog/archiving-five-ai-coding-agents/)

**Turn your scattered AI coding sessions into one archive you own.** An agent skill that collects them from every
tool and every computer you use, into files you can search, keep, and hand back to an agent to study.

## Why use it

- **One history instead of many.** Claude Code, Codex, Antigravity, Cursor, Copilot and Claude desktop each keep their
  own records, in their own format, on the computer where you ran them. This brings them together.
- **You hold the data.** It lives in your folder, your cloud storage and, if you want, your own private GitHub repo.
  There is no service to sign up for. The files are open formats (JSON, Markdown, SQLite), readable without this tool.
- **It outlasts the tools.** Some delete old transcripts: Claude Code does after 30 days by default. Your copy stays.
- **Your agent can learn from it.** Past sessions become a body of text to research: what keeps breaking, what you
  decided and why, which fix worked last time.
- **Simple.** Install once, then ask in plain words. No packages to install beyond Python.

## Get started

**1. Install the skill**

```bash
git clone https://github.com/biomystery/session-archiver ~/session-archiver
~/session-archiver/scripts/link-skill.sh
```

**2. Tell your agent:** *"Set up session-archiver and archive my agent sessions."*

It finds the agents on this computer, asks where to keep the copy, then archives and checks it.

**3. Use it.** Just ask:

| You want to | Say |
|---|---|
| Find something | *"What did I ask Antigravity about quota?"* |
| Learn from your history | *"Go through my past sessions: which problems keep coming back, and what fixed them?"* |
| See your usage | *"How much did I use each tool this month?"* |
| Keep it current | *"Archive my sessions every week."* |
| Add a computer | *"Archive this computer into the same folder as my other one."* |

Works with Claude Code, Codex, Cursor, Antigravity (`agy`) and GitHub Copilot. Needs Python 3.11+; tested on macOS only.
[Which skill folders it uses](#skill-folders).

## Where your data lives

You choose. The agent asks before the first backup.

| Place | What it holds | Good for |
|---|---|---|
| **Cloud storage** (OneDrive, iCloud Drive, Dropbox, Google Drive) or any folder | Redacted sessions and the search index from every computer | The shared archive that brings your computers together |
| **Private GitHub repo** (optional) | Redacted Markdown from every computer: one folder per computer, one readable file per session | Browsing, version history, a second off-site copy |
| **Raw originals** (optional) | Unredacted copies of the tools' own files | Exact recovery. Never pushed to git |

Know this before the first run:

- **The default is a synced cloud folder** if you have one, otherwise `~/AI-Session-Archive`. In a cloud folder, the
  redacted sessions and index sync to that provider. Raw is off there unless you turn it on; if you do, the unredacted
  originals sync too.
- **In a local folder, raw is on.** Cloud folders are recognized by path, so the tool will not notice if your
  `~/Documents` or `~/Desktop` syncs through iCloud. Pick a folder you know stays local.
- **Redaction is not a guarantee.** It matches known secret patterns; it misses formats it doesn't know, and it cannot
  tell that a clean-looking transcript is confidential. Treat the redacted copy as private too.
- **An agent that reads the archive sends what it reads to its model provider,** as with any file. Point it at the
  redacted copy, not at raw.
- **If someone else manages the computer,** check their policy first.

## More than one computer

Point every computer at the same archive folder. Each writes to its own subfolder, and one search covers them all.
There is no limit on how many.

```mermaid
flowchart LR
    A["Laptop"] --> L
    B["Desktop"] --> D
    C["Mac mini"] --> M
    E["Next computer"] -.-> N
    subgraph F["One archive folder (cloud-synced or shared)"]
        L["laptop/"]
        D["desktop/"]
        M["mac-mini/"]
        N["next-computer/"]
    end
    F -->|reindex| S["One search<br/>every tool, every computer"]
```

Details: [docs/CLI.md](docs/CLI.md#more-than-one-computer).

## How it works

The skill drives a small Python command-line tool (standard library only). Your agents already write every session to
disk; the tool reads those files without modifying them, and keeps up to three copies:

```mermaid
flowchart LR
    subgraph sources["Agent session stores (read-only)"]
        A["Claude Code<br/>~/.claude"]
        B["Codex<br/>~/.codex"]
        C["Antigravity / agy<br/>~/.gemini/antigravity-cli"]
        D["Cursor CLI<br/>~/.cursor"]
        E["Cursor IDE<br/>state.vscdb"]
        F["Copilot, Claude desktop,<br/>Claude prompt history"]
    end
    sources --> R["Tier 0 · raw (optional)<br/>originals, unredacted<br/>never in git"]
    sources --> N["Tier 1 · normalized<br/>redacted JSONL.gz<br/>source of truth"]
    N --> I["SQLite FTS5 index<br/>full-text search"]
    N --> M["Tier 2 · Markdown<br/>readable copy"]
    M --> G{"audit gate<br/>second pass, same rules"}
    G -->|0 matches| P["optional: private GitHub repo"]
    G -->|any match| X["blocked"]
```

| Tier | What | Where |
|---|---|---|
| Tier 0 `raw/` | Originals, **unredacted**: exact copies of session files, snapshots or filtered exports of databases | Archive folder only, never git. Off by default in a recognized cloud folder. |
| Tier 1 `norm/` | Normalized, redacted sessions | Archive folder, shared across your machines. |
| Index | SQLite + FTS5 search index | Local disk (`~/.local/share/session-archiver/`), plus a copy in the archive folder (`index/<profile>/`). |
| Tier 2 Markdown | Readable, redacted archive | Local folder (`~/session-archive-<profile>`), optionally pushed to a **private** GitHub repo. Redacted Markdown only, never raw. |

Publishing is guarded in code: it stops if `audit` finds a match, if the repo is not private, or if a raw or database
file would be included.

### Skill folders

The install script links one [`SKILL.md`](skills/session-archiver/SKILL.md) into two folders, and never replaces a real
file or folder:

| Folder | Read by |
|---|---|
| `~/.claude/skills/` | Claude Code |
| `~/.agents/skills/` | Codex, Cursor, Antigravity (`agy`), GitHub Copilot |

Claude Code, Codex and Cursor have been tested loading the skill from a plain request; the folder for Antigravity and
Copilot comes from their documentation. For another agent, link or copy `skills/session-archiver` into its skills folder
(Muse: `~/workspace/custom-skills/`). The agent must be able to run shell commands.

## More

- **[docs/CLI.md](docs/CLI.md)** — every command and setting, two separate archives, usage telemetry
- **[DESIGN.md](DESIGN.md)** — schema, design decisions, and how it compares with similar tools
- **Tests:** `python3 -m unittest discover -s tests`

## License

[MIT](LICENSE)
