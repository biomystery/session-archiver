# session-archiver — design

## Goals

1. **Never lose a session** to vendor retention (Claude Code defaults to 30 days) or tool upgrades.
2. **One canonical, redacted format** across Claude Code, Codex, Antigravity, Cursor CLI, Cursor IDE, Copilot and Claude desktop.
3. **Search** in English and Chinese, across machines.
4. **Careful sharing**: redacted Markdown in a private repo; content-free usage telemetry.
5. Zero dependencies (Python 3.11 stdlib), idempotent, cron-friendly.

## Prior art (Phase 1 benchmark)

From public pages read in December 2026; check upstream for current state.

| project | scope | strengths we borrowed | gaps for this use case |
|---|---|---|---|
| `grapeot/ai_session_export` | export AI agent sessions to readable files | multi-tool export → Markdown as the human-facing format | no append-only raw tier, no secret audit, no cross-machine index/telemetry |
| [`cass`](https://github.com/Dicklesworthstone/coding_agent_session_search) | TUI/CLI that indexes many agents' local histories for full-text search | normalize many agents into one searchable model; connectors per tool | already has a raw mirror, redacts before indexing and keeps deleted sessions; we found no publish-blocking audit, per-session routing between archives or content-free usage export |
| [Contrail](https://github.com/strangeloopcanon/contrail) | redacted timeline plus separate snapshots of native history | (surveyed after our design) | we found no publish-blocking audit or per-session routing between archives |
| [Annuli](https://github.com/DnaMes/annuli) | many tools into one readable archive; keeps sessions the tool deletes | (surveyed after our design) | does not describe its archive as a copy of the originals |
| [agentattic](https://github.com/celaldrg/agentattic) | backup and undelete for the major CLIs | (surveyed after our design) | secret masking is optional; no Antigravity in the tools it lists |
| SpecStory | editor extension/CLI that saves AI chat history as Markdown in the project | auto-capture; Markdown-in-repo workflow | per-project, mixes transcripts into code repos; limited coverage of CLIs like Antigravity |
| `claude-code-transcripts` | convert Claude Code JSONL sessions to HTML/Markdown for sharing | streamed-row merging by message id; collapsed tool calls | Claude Code only; no redaction guarantees, no index |
| `agy-reader` | read Antigravity conversations | showed Antigravity data is protobuf/SQLite and readable without the app | Antigravity only; read-only viewer |

What we did not find described together on one page: a three-tier design (raw / norm+index / Markdown), redaction
enforced by an `audit` gate, dual FTS5 (unicode61 + trigram) for CJK, two-level model
tracking, per-session routing between archives, and an allowlisted, validated telemetry export.

## Architecture

```
adapters/*  ──▶  model.Session  ──▶  redact.scrub  ──▶  norm/*.jsonl.gz (canonical)
   │                                        ├──▶  index.sessions.db (dual FTS5)
   │                                        └──▶  render_md → sessions/**/*.md + manifest.jsonl
   └──▶  backup_items() ──▶ backup.py ──▶ raw/ (allowlist + denylist, append-only, WAL-safe)
```

- **Tier 0 raw** (optional, `keep_raw`; archive folder `raw/<profile>/<machine>/<tool>/`): copies of allowlisted
  session files; SQLite via `Connection.backup()` to a temp file + `os.replace`. Never deletes;
  a rewritten (non-append) file keeps its predecessor as `*.prev-<UTC>`.
  Cursor `state.vscdb` is **not** copied (its `ItemTable` holds auth tokens); only
  `composerData:*` / `bubbleId:*` rows are merged into a separate SQLite file, which
  keeps rows Cursor later deletes.
- **Tier 1 norm** (archive folder `norm/<profile>/<machine>/`): one gzip JSONL per session
  (header line + messages), redacted and `$HOME`→`~`, deterministic gzip (`mtime=0`).
  This is the source of truth for `reindex` and cross-machine merging.
- **Tier 1 index** (local `index/sessions.db`, copied to the archive folder's
  `index/<profile>/<machine>.sessions.db`).
- **Tier 2 Markdown** (`~/session-archive-<profile>`): one file per session, YAML front
  matter, thinking in collapsed `<details>` capped at 4,000 chars, tool calls and results
  collapsed and capped; `manifest.jsonl` has one metadata row per session.

## Sources and adapters

| tool | source | notes |
|---|---|---|
| claude | `~/.claude/projects/<slug>/<id>.jsonl`, `<id>/subagents/*.jsonl` | streamed assistant rows merged by `message.id` (usage counted once); `isApiErrorMessage` + `apiErrorStatus: 429` → `rate_limited`; `isMeta`/compact summaries → system |
| codex | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`, `session_index.jsonl` | developer + harness-injected user items dropped (`content_item_kinds`); `token_usage_record` → per-step model/tokens/latency |
| antigravity | `brain/<cid>/.system_generated/logs/transcript_full.jsonl` | `USER_INPUT/PLANNER_RESPONSE/GENERIC/SYSTEM_MESSAGE/CHECKPOINT`; step `error` → error/429; fallback: `conversations/<cid>.db` protobuf (`step_type` 14/15/132/101/23), flagged `partial`; older agy builds omit step `model` → backfilled from `conversations/<cid>.db` `gen_metadata` (one row per PLANNER_RESPONSE, same order) via a `MODEL_PLACEHOLDER_*` → name map learned from sessions that record both; titles from `conversation_summaries.db`; 429s from `log/cli-*.log` persisted to state and time-window attributed |
| cursor-cli | `~/.cursor/chats/<ws>/<agent>/store.db` | `meta['0']` = hex(JSON); `latestRootBlobId` protobuf field 1 = ordered message blob ids; per-message model from `providerOptions.cursor.modelName`, session-level `lastUsedModel`; user `<timestamp>` tags give per-turn times |
| copilot | VS Code `chatSessions/*.json`, `*.jsonl` | empty chats skipped |
| claude-desktop | `~/Library/Application Support/Claude/local-agent-mode-sessions` | same JSONL as Claude Code, one private `.claude` per session |
| claude-history | `~/.claude/history.jsonl` | prompts only, for sessions whose transcript is gone; flagged `partial`, no raw backup |
| cursor-ide | `globalStorage/state.vscdb` `cursorDiskKV` | `composerData:<id>.fullConversationHeadersOnly` orders `bubbleId:<id>:<b>`; IDE agent transcripts not owned by CLI/composer are a lossy fallback |

**WAL read gotcha.** Opening a live DB with `?mode=ro` can fail with "unable to open
database file" when the `-shm`/`-wal` can't be created or locked. `util.sqlite_readonly`
tries `mode=ro` → copy db+wal+shm to a private temp dir → `immutable=1`. Every source DB
is opened read-only; nothing is ever written to a tool's directory.

## Canonical model & index schema

`Session(tool, source_id, machine, profile, title, cwd, started_at, ended_at, parent_id,
session_model, messages[], partial)`;
`Message(seq, role∈{user,assistant,tool,system}, text, thinking, ts, model, tool_calls[],
tool_name, tokens_in/out/cache_read/cache_write/thinking, latency_ms, status∈{ok,error,rate_limited}, error)`.
`gid = "<tool>:<source_id>"`, `session_hash = sha256(gid)`.

```
sessions(gid PK, session_hash, tool, source_id, machine, profile, title, cwd, started_at, ended_at,
         parent_id, primary_model, models_used JSON, n_messages, n_user, n_assistant, n_tool_calls,
         tokens_in, tokens_out, tokens_cache_read, tokens_cache_write, tokens_thinking,
         latency_ms, error_429_count, error_count, partial, content_hash, md_path)
messages(id PK, gid, seq, role, ts, model, n_tool_calls, tool_names, tokens_*, latency_ms, status, body)
messages_fts USING fts5(body, content='messages', tokenize='unicode61 remove_diacritics 2')
messages_tri USING fts5(body, content='messages', tokenize='trigram')
```

**Two-level model tracking**: `messages.model` on every assistant step (Claude, Codex,
Antigravity, Cursor IDE, and Cursor CLI where `providerOptions` has it);
`sessions.primary_model` (most steps; ties → first used) + `sessions.models_used` (distinct, in
order of first use). If no step carries a model, the session-level hint (Cursor CLI
`meta.lastUsedModel`) is used.

**Search routing**: no CJK → unicode61 + bm25; CJK with every term ≥ 3 chars → trigram MATCH;
shorter CJK terms → `LIKE` (trigram can't match < 3 chars; unicode61 treats a CJK run as one token).

Metric definitions: `latency_ms` = gap between the prompt/previous step and the model step
(session value = median); `error_count` = API errors + failed tool calls + 429s;
`error_429_count` = rate-limit steps + log-attributed 429 events.

## Redaction

Rule set in `redact.py` (private keys, Anthropic/OpenAI/OpenRouter/GitHub/GitLab/AWS/Google/
Slack/Stripe/HF/npm tokens, JWTs, bearer tokens, URL credentials, credential assignments,
emails). All rules anchor on token boundaries (`task-29` ≠ `sk-…`), and the generic
assignment rule requires a credential-shaped value (length ≥ 16, mixed classes, entropy ≥ 3,
not an identifier, dotted code reference or path), so `max_tokens_per_user` and
`token = authHeader.replace(...)` stay as they are. Replacements are `[REDACTED:<label>]`, so redaction is idempotent and
`audit` (same rules) must find 0 hits in Markdown and `norm/`. It catches files that skipped redaction or were
redacted under older rules or another machine's `extra_terms`; it cannot catch a format the rules don't know. Emails are redacted except
public no-reply/git addresses. `$HOME` (and the `-Users-<me>` slug form) → `~`;
any other `/Users/<name>` or `/home/<name>` → `/Users/[REDACTED:user]`.

## Idempotency

- source fingerprint per unit = code version (hash of package sources) + size/mtime of
  source files (+ `-wal`) + attributed log events → unchanged units are not parsed;
- `content_hash` of the redacted session → unchanged sessions are not re-indexed;
- every file write is write-if-changed (deterministic gzip, deterministic Markdown,
  sorted manifest) → a re-run on unchanged inputs writes 0 files.
  A session that is still running changes between runs and is re-processed — expected.

## Raw is opt-in in the cloud

Raw is unredacted, and the archive folder may be picked automatically. So a new setup turns raw off when that folder is
a recognized cloud folder, and the skill must ask before the first backup. Recognition is by path only: a `~/Documents`
or `~/Desktop` synced through iCloud is not detected.

## Publishing rules

`publish.py`: repos are only created with `gh repo create --private`; `gh repo view --json
isPrivate` must be `true` before any push; never `--force`; refuses to commit `raw/`,
`norm/`, `*.db`/`*.sqlite`, files > 5 MB or a tree > 100 MB, and refuses if `audit` fails.

Computers share one repo, a folder each. A push first merges what the others pushed (histories may be unrelated), rebuilds
`manifest.jsonl` from both sides, and audits the merged tree. A computer's own sessions are audited before the commit.

## Profiles & machines

`profile` (personal|work) separates archive subtrees and Markdown repos; `machine` is in
every path and every telemetry row. Several machines can share
one archive folder: each writes only its own subtree, and `reindex` merges them into one search index. A machine can also
run with `onedrive = ""` and `archive_repo = ""` (local index only).
