# Command line

The [skill](../skills/session-archiver/SKILL.md) runs these commands for you. Use them directly if you want to work
without an agent, or to schedule the archive yourself. For what the tool is and how to install it, see the
[README](../README.md).

- [Everyday use](#everyday-use)
- [All commands](#commands)
- [Settings](#settings): raw backup, retention, more than one computer, sources
- [Keep two archives apart](#optional-keep-two-archives-apart)
- [Usage telemetry](#telemetry-export-quota--usage-telemetry-zero-content)

## Everyday use

Needs Python 3.11+ and SQLite with FTS5 trigram; `doctor` checks both.

```bash
cd ~/session-archiver
./session-archiver init          # zero-config: hostname as machine id, auto-detected archive folder
./session-archiver doctor        # python/sqlite/FTS5-trigram, sources found, Claude retention
./session-archiver scan          # what would be archived (read-only)
./session-archiver run           # backup (if raw is on) + sync + audit; schedule this with cron/launchd
./session-archiver stats
./session-archiver search Antigravity
./session-archiver show <gid>    # print one session, from any computer in the archive
```

Search also matches inside Chinese, Japanese and Korean text (`search 配额`); the right index is picked automatically.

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

## Settings

The config file is `~/.config/session-archiver/config.toml`.

### Raw backup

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

Never copied to raw: `auth.json`, `settings.json`, `config.*`, `cache/`, `log/`, `bin/`, Cursor `ItemTable` (auth
tokens) — enforced by an allowlist *and* a denylist guard.

### Claude Code retention

To stop Claude Code from deleting transcripts after 30 days, add this to `~/.claude/settings.json` (keep your other
keys):

```json
{ "cleanupPeriodDays": 3650 }
```

### More than one computer

1. **Install** on each computer, the same way as the first.
2. **Configure:** `init --machine my-laptop --onedrive <the same archive folder>` (any folder, not only OneDrive). Each
   computer writes to its own `<profile>/<machine>/` subfolder, so they never overwrite each other as long as each has a
   **unique machine id** (default: the hostname). If the same folder is auto-detected on all of them, plain `init` is enough.
3. **Run** `run` on each computer, then `reindex` on any of them: it builds one search index from every computer's `norm/`.

To keep one computer's sessions on that computer only, set `onedrive = ""` and `archive_repo = ""` in its config.

Put the same `[redact] extra_terms` (account handles, usernames) in every computer's config. Each one redacts with its own
list; `audit --all-machines` finds terms that one computer knew and another did not.

All computers can share one private GitHub repo, with one folder each (`sessions/<machine>/`). Run
`publish --create OWNER/NAME --push` with the same name on every computer: it creates the repo the first time, and after
that merges what the other computers pushed before pushing its own. So each computer also ends up with the Markdown of
the others, as of its last push. `publish` then audits all of it, so use the same `extra_terms` everywhere: a term that one
computer missed stops the others from publishing until that computer adds it, runs `sync --force` and publishes again.

### Sources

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
