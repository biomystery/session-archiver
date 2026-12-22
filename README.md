# session-archiver

Keep your own copy of your AI coding-agent sessions, from every tool and every computer you use: archive,
redact, index and search them in one place. Pure Python 3.11 standard library, zero dependencies.

Some tools delete old transcripts (Claude Code after 30 days by default), and every tool stores them
differently (JSONL, SQLite + protobuf, content-addressed blobs). `session-archiver` keeps a normalized,
redacted copy, a searchable SQLite index, a readable Markdown archive and, if you want it, an unredacted
raw backup.

Sources: **Claude Code, OpenAI Codex, Google Antigravity (`agy`), Cursor CLI, Cursor IDE, GitHub Copilot
in VS Code, Claude desktop local agent sessions,** and the prompt history of Claude Code sessions whose
transcript is already gone.

## Before you run it: know where the copy goes

The archive folder defaults to a **synced cloud folder** (OneDrive, iCloud Drive, Dropbox, Google Drive)
if you have one, otherwise `~/AI-Session-Archive`.

- **In a cloud folder,** the redacted sessions and the search index sync to that provider. Raw is off
  unless you turn it on; if you do, the unredacted originals sync too.
- **In a local folder,** raw is on. Cloud folders are recognized by path, so the tool will not notice if
  your `~/Documents` or `~/Desktop` syncs through iCloud. Pick a folder you know stays local.
- **To choose,** pass any folder to `init --onedrive DIR` (the flag is not limited to OneDrive), and add
  `--no-raw` to skip the originals.

If someone else manages the computer, check their policy first.

Redaction and `audit` match known secret patterns. They miss formats the rules don't know, and they cannot
tell that a clean-looking transcript is confidential. Treat the redacted copy as private too.

## How it works

Your agents already write every session to disk, each in its own format and place. `session-archiver` reads
those stores without modifying them.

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
    N --> I["SQLite FTS5 index<br/>English + Chinese search"]
    N --> M["Tier 2 · Markdown<br/>readable copy"]
    M --> G{"audit gate<br/>second pass, same rules"}
    G -->|0 matches| P["optional: private GitHub repo"]
    G -->|any match| X["blocked"]
```

Only the agents installed on your machine are archived; missing ones are skipped.

### Where each tier goes

| Tier | What | Where |
|---|---|---|
| Tier 0 `raw/` | Originals, **unredacted**: exact copies of session files, snapshots or filtered exports of databases | Archive folder only, never git. Off by default in a recognized cloud folder. |
| Tier 1 `norm/` | Normalized, redacted sessions | Archive folder, shared across your machines. |
| Index | SQLite + FTS5 search index | Local disk (`~/.local/share/session-archiver/`), plus a copy in the archive folder (`index/<profile>/`). |
| Tier 2 Markdown | Readable, redacted archive | Local folder (`~/session-archive-<profile>`), optionally pushed to a **private** GitHub repo. Redacted Markdown only, never raw. |

### Keeping raw is optional

Raw is your insurance: if an adapter ever mis-parses a format, the original is still there to re-extract
from. It is deliberately not redacted, so it can contain secrets, paths and temp files. An existing config
that names a cloud folder and has no `keep_raw` key keeps raw **on**; `doctor` warns about it.

```bash
./session-archiver init              # cloud folder detected -> keep_raw = false, with a notice
./session-archiver init --raw        # keep raw anyway (it will sync, unredacted)
./session-archiver init --no-raw     # never keep raw
# or edit ~/.config/session-archiver/config.toml:  keep_raw = true / false
```

With raw off, `backup` is skipped and everything else — normalized redacted
copy, search index, Markdown archive, audit — works exactly the same,
reading straight from the agents' own stores. The trade-off: once an agent
deletes its own history, there is no original to recover from, only the redacted
normalized copy.

## Install as an agent skill

This is the intended way to use it:

```bash
git clone https://github.com/biomystery/session-archiver ~/session-archiver
~/session-archiver/scripts/link-skill.sh
```

The script links `skills/session-archiver` into two folders, and never replaces a real file or folder:

| Folder | Read by |
|---|---|
| `~/.claude/skills/` | Claude Code |
| `~/.agents/skills/` | Codex, Cursor, Antigravity (`agy`), GitHub Copilot |

For another agent, link or copy `skills/session-archiver` into its skills folder (Muse:
`~/workspace/custom-skills/`). Any agent that can read a `SKILL.md` and run shell commands can use it.

Then say: *"Set up session-archiver and archive my agent sessions."* The agent asks about the raw tier
before the first backup, then runs `init`, `doctor` and the first `run`. You can also ask it to schedule
`run` weekly.

## Quick start (command line)

Needs Python 3.11+ and SQLite with FTS5 trigram; `doctor` checks both. Tested on macOS only: the default
paths for Cursor IDE, Copilot and Claude desktop are macOS paths (override them under `[sources]`).

```bash
cd ~/session-archiver
./session-archiver init            # zero-config: hostname as machine id, auto-detected archive folder
./session-archiver doctor        # python/sqlite/FTS5-trigram, sources found, Claude retention
./session-archiver scan          # what would be archived (read-only)
./session-archiver backup        # raw/ cold backup (skipped if keep_raw = false)
./session-archiver sync          # norm/ + index + redacted Markdown + manifest.jsonl
./session-archiver audit         # must report 0 matches (exit 1 otherwise)
./session-archiver stats
./session-archiver search Antigravity
./session-archiver search 配额            # CJK: trigram / substring search
```

Keep Claude Code transcripts from being deleted after 30 days — add to
`~/.claude/settings.json` (keep your other keys):

```json
{ "cleanupPeriodDays": 3650 }
```

Automate with cron/launchd: `./session-archiver run` (= backup + sync + audit).

## Architecture (3 tiers)

```
 sources (read-only)                Tier 0 raw (optional)           Tier 1 norm + index            Tier 2 publish
 ~/.claude/projects/*.jsonl   ─┐    raw/<profile>/<machine>/<tool>/  norm/<profile>/<machine>/       ~/session-archive-<profile>/
 ~/.codex/sessions/**.jsonl    │     allowlisted files only           <tool>/<id>.jsonl.gz           sessions/<machine>/<tool>/YYYY/MM/*.md
 ~/.gemini/antigravity-cli/    ├──▶  SQLite via backup() + rename ─▶  (redacted, $HOME→~, full)  ─▶  manifest.jsonl
 ~/.cursor/chats/*/store.db    │     append-only, never deleted       local index/sessions.db          (git, PRIVATE GitHub repo)
 Cursor state.vscdb (composer)─┘                                      + copy in index/<p>/      
```

| Tier | Where | Contents | In git? |
|---|---|---|---|
| raw | `<archive folder>/raw/<profile>/<machine>/` | copies of session files, SQLite snapshots, filtered Cursor IDE export | **never** |
| norm | `<archive folder>/norm/<profile>/<machine>/` | canonical redacted JSONL.gz (incl. full thinking) | no |
| index | `~/.local/share/session-archiver/index/sessions.db` (+ copy in the archive folder) | sessions, messages, dual FTS5 | **never** |
| md | `~/session-archive-<profile>/` | redacted Markdown, thinking capped at 4,000 chars | yes (private) |

Never copied to raw: `auth.json`, `settings.json`, `config.*`, `cache/`, `log/`,
`bin/`, Cursor `ItemTable` (auth tokens) — enforced by an allowlist *and* a denylist guard.

## Commands

| command | what it does |
|---|---|
| `init [--machine M] [--profile P] [--onedrive DIR] [--raw\|--no-raw]` | write config (all optional; sensible defaults) |
| `doctor` | environment + source checks |
| `scan [--tools ...]` | list sources, units, raw sizes |
| `route [--review F.csv] [--apply F.csv]` | show how sessions are routed between two profiles, review held ones |
| `backup [--dry-run]` | Tier 0 raw backup |
| `sync [--force] [--no-md] [--tools ...]` | Tier 1+2, incremental and idempotent |
| `run [--dry-run]` | backup (skipped if raw is off or `onedrive = ""`) + sync + audit; `--dry-run` previews the backup only |
| `audit [--md-only] [--all-machines]` | leak scan of Markdown + norm, exit 1 on any hit |
| `stats` | per-tool counts, tokens, models, disk usage |
| `search QUERY [--tool T] [--engine auto\|fts\|trigram\|like] [--all-roles] [--json]` | full-text search |
| `show GID` | print a session's Markdown |
| `reindex [--this-machine]` | rebuild index from `norm/` (all machines → cross-machine search) |
| `telemetry-export --out F.json\|F.csv [--tool T] [--machine M] [--since D]` | anonymized telemetry |
| `publish [--create OWNER/NAME] [--push]` | commit Markdown repo; push only to a verified **private** repo |

## More than one computer

Sessions live on the computer where you ran the agent. `session-archiver` brings them together: install it on each
computer, point every one at the same archive folder, and search them all from any of them. There is no limit on how many.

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

1. **Install** on each computer, the same way as the first.
2. **Configure:** `init --machine my-laptop --onedrive <the same archive folder>`. Each computer writes to its own
   `<profile>/<machine>/` subfolder, so they never overwrite each other as long as each has a **unique machine id**
   (default: the hostname). If the same folder is auto-detected on all of them, plain `init` is enough.
3. **Run** `run` on each computer, then `reindex` on any of them: it builds one search index from every computer's `norm/`.

To keep one computer's sessions on that computer only, set `onedrive = ""` and `archive_repo = ""` in its config.

Put the same `[redact] extra_terms` (account handles, usernames) in every computer's config. Each one redacts with its own
list; `audit --all-machines` finds terms that one computer knew and another did not.

## Other sources

| tool | source | notes |
|---|---|---|
| `copilot` | VS Code `chatSessions/*.json`, `*.jsonl` | unused (empty) chats are skipped |
| `claude-desktop` | Claude desktop app local agent sessions | folder comes from the session's selected folder |
| `claude-history` | `~/.claude/history.jsonl` | prompts only, for sessions whose transcript was already deleted; no raw backup |

`claude-history` prompts cannot be recovered into full sessions: the transcript was gone before archiving began.

An existing config keeps its own `tools` list: add these names to it to turn them on.

## Optional: keep two archives apart

If you want two separate archives from one computer, use two configs (`--config`), each with its own `profile`,
`onedrive` and `local`, and the same `[route]` table. The two profile names are `personal` and `work`:

```toml
[route]
decisions = "~/.config/session-archiver/decisions.json"
work_paths = ['/projects/acme_']        # regexes on the session folder
personal_paths = ['/notes(/|$)']
work_terms = ['acme']                   # any hit, in transcript or raw files, blocks "personal"
```

`backup` and `sync` then store only sessions routed to that profile. Anything unclear is **held**
(stored nowhere, so review held sessions before the tool's own cleanup reaches them): `route --review held.csv`, fill in the `decision` column (`work`, `personal`, `hold`),
then `route --apply held.csv`. Files shared by many sessions (e.g. `history.jsonl`) are not backed up when routing is on.

## `telemetry-export` (quota & usage telemetry, zero content)

```bash
./session-archiver telemetry-export --out ~/agy_quota.json --tool antigravity   # alias: agy
./session-archiver telemetry-export --out ~/all.csv --since 2026-12-01
```

Per session: `machine, profile, tool, session_hash (sha256 of gid), started_at, ended_at,
primary_model, models_used, n_messages, n_tool_calls, tokens_in, tokens_out,
tokens_cache_read, tokens_cache_write, tokens_thinking, latency_ms (median per model call),
error_429_count, error_count`. JSON adds `steps[]` (`t, model, tokens_*, latency_ms,
n_tool_calls, status, is_429`) and, for Antigravity, `unattributed_429_events[]`.

**Zero prompt/assistant text, file paths, cwd/repo names or code**: output is built from a
field allowlist and then validated — any unknown key or any string value not matching a
strict pattern (ISO timestamp, sha256, model id, enum) aborts the export. The `machine` field defaults to
the computer's hostname: set `machine` in the config if that is sensitive.

Antigravity 429s: per-step `error` fields in `transcript_full.jsonl` plus `HTTP 429 /
RESOURCE_EXHAUSTED` events from `log/cli-*.log` (persisted because logs rotate) and
attributed to the session whose time window contains them.

## Tests

```bash
python3 -m unittest discover -s tests
```

Covers the redaction corpus (true positives + observed false positives such as `task-29`,
`max_tokens_per_user`, `authHeader.replace`), the protobuf decoder, WAL-safe SQLite reads,
deterministic Markdown, dual FTS5 + CJK trigram search, telemetry zero-text guarantee,
adapters, backup denylist and end-to-end idempotency.

See [DESIGN.md](DESIGN.md) for the prior-art comparison, schema and decisions.

## License

[MIT](LICENSE)
