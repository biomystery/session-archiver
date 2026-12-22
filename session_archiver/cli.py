"""session-archiver command line."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import __version__
from . import config as config_mod
from .index import connect_read
from .util import dir_size, human


def _cfg(args) -> config_mod.Config:
    return config_mod.load(Path(args.config).expanduser() if args.config else None)


def _tools(args):
    return [t.strip() for t in args.tools.split(",")] if getattr(args, "tools", None) else None


# ------------------------------------------------------------------ commands
def cmd_init(args) -> int:
    p = Path(args.config).expanduser() if args.config else config_mod.DEFAULT_CONFIG_PATH
    if p.exists() and not args.force:
        print(f"config exists: {p} (use --force to overwrite)")
        return 1
    p.parent.mkdir(parents=True, exist_ok=True)
    onedrive = args.onedrive if args.onedrive is not None else str(config_mod.detect_archive_base())
    cloud = config_mod.is_cloud_path(Path(onedrive)) if onedrive else False
    # Raw is unredacted: never default it into a synced cloud folder.
    keep_raw = args.raw or (not args.no_raw and not cloud)
    text = config_mod.EXAMPLE_CONFIG.format(
        machine=args.machine or config_mod.default_machine(),
        profile=args.profile,
        onedrive=onedrive,
        keep_raw="true" if keep_raw else "false",
        archive_repo=f"~/session-archive-{args.profile}")
    p.write_text(text)
    print(f"wrote {p}")
    print(f"archive dir: {onedrive or '(disabled)'}" + (" (synced cloud folder)" if cloud else ""))
    if keep_raw:
        print("raw backup: on (keep_raw = true) — unredacted originals in the archive folder")
        if cloud:
            print("WARNING: that folder syncs to a cloud provider; raw transcripts will upload.")
    elif cloud and not args.no_raw:
        print("raw backup: off by default (keep_raw = false) — the archive folder syncs to a")
        print("  cloud provider and raw is unredacted. To keep raw anyway, set keep_raw = true")
        print("  in the config, or re-run init with --raw or a local --onedrive folder.")
    else:
        print("raw backup: off (keep_raw = false)")
    return 0


def cmd_doctor(args) -> int:
    from .adapters import get_adapters
    cfg = _cfg(args)
    ok = True

    def line(status: bool | None, msg: str):
        nonlocal ok
        mark = {True: "ok  ", False: "FAIL", None: "warn"}[status]
        if status is False:
            ok = False
        print(f"[{mark}] {msg}")

    line(sys.version_info >= (3, 11), f"python {sys.version.split()[0]} (need >= 3.11)")
    try:
        c = sqlite3.connect(":memory:")
        c.execute("create virtual table t using fts5(x, tokenize='trigram')")
        line(True, f"sqlite {sqlite3.sqlite_version} with FTS5 + trigram")
    except sqlite3.Error as e:
        line(False, f"sqlite {sqlite3.sqlite_version}: FTS5 trigram unavailable ({e})")
    line(True if cfg.path else None,
         f"config: {cfg.path or 'none (zero-config defaults)'} (machine={cfg.machine}, profile={cfg.profile})")
    if cfg.onedrive:
        parent = cfg.onedrive.parent
        line(True, f"archive dir: {cfg.onedrive}" + ("" if parent.exists() else " (will be created)"))
    else:
        line(None, "onedrive disabled: no raw/ cold backup, norm/ kept locally")
    if not cfg.keep_raw:
        line(None, "keep_raw = false: Tier 0 raw backup off (norm/index/markdown only)")
    elif config_mod.is_cloud_path(cfg.onedrive):
        line(None, "keep_raw = true with a synced cloud archive folder: unredacted raw will upload")
    line(True, f"local: {cfg.local}")
    if cfg.archive_repo:
        line(True, f"archive repo: {cfg.archive_repo}")
    for ad in get_adapters(cfg):
        line(True if ad.available() else None, f"source {ad.tool:12s} {ad.root} {'found' if ad.available() else 'not found'}")
    cs = Path("~/.claude/settings.json").expanduser()
    if cs.exists():
        try:
            days = json.loads(cs.read_text()).get("cleanupPeriodDays")
            line(bool(days and days >= 365), f"claude settings.json cleanupPeriodDays={days} (default 30 deletes old transcripts)")
        except json.JSONDecodeError:
            line(False, "claude settings.json is not valid JSON")
    import shutil
    line(True if shutil.which("gh") else None, "gh CLI " + ("found" if shutil.which("gh") else "not found (publish --push unavailable)"))
    return 0 if ok else 1


def cmd_scan(args) -> int:
    from .adapters import get_adapters
    cfg = _cfg(args)
    print(f"{'tool':12s} {'units':>6s} {'raw files':>10s} {'raw size':>10s}  root")
    for ad in get_adapters(cfg, _tools(args)):
        if not ad.available():
            print(f"{ad.tool:12s} {'-':>6s} {'-':>10s} {'-':>10s}  {ad.root} (not found)")
            continue
        units = ad.units()
        items = list(ad.backup_items())
        size = sum(i.src.stat().st_size for i in items if i.src.exists())
        print(f"{ad.tool:12s} {len(units):6d} {len(items):10d} {human(size):>10s}  {ad.root}")
    return 0


def cmd_route(args) -> int:
    from collections import Counter
    from .route import Router, get_router
    cfg = _cfg(args)
    if cfg.route is None:
        print("no [route] table in this config; every session is stored under one profile")
        return 1
    if args.apply:
        print("recorded:", dict(Router(cfg).apply_review(Path(args.apply).expanduser())))
    router = get_router(cfg)
    for (p, why), n in sorted(Counter((r.profile, r.reason) for r in router.routes.values()).items()):
        print(f"  {p:9s} {n:4d}  {why}")
    if args.review:
        out = Path(args.review).expanduser()
        print(f"wrote {router.write_review(out)} held sessions to {out}")
    for e in router.errors:
        print("  ERROR", e)
    return 1 if router.errors else 0


def cmd_backup(args) -> int:
    if not _cfg(args).keep_raw:
        print("raw backup skipped: keep_raw = false in config (set keep_raw = true to enable)")
        return 0
    from .backup import run_backup
    cfg = _cfg(args)
    rep = run_backup(cfg, _tools(args), dry_run=args.dry_run)
    print(f"raw backup -> {cfg.raw_dir}")
    for t, d in rep.per_tool.items():
        print(f"  {t:12s} files={d['files']:5d} written={d['written']}")
    print(f"copied={rep.copied} updated={rep.updated} unchanged={rep.unchanged} versioned={rep.versioned} "
          f"bytes_written={human(rep.bytes_written)}")
    if rep.routed_out:
        print(f"not backed up here (other profile, held, or shared file): {rep.routed_out}")
    for r in rep.refused:
        print("  REFUSED", r)
    for e in rep.errors:
        print("  ERROR", e)
    return 1 if rep.errors else 0


def cmd_sync(args) -> int:
    from .sync import run_sync
    cfg = _cfg(args)
    rep = run_sync(cfg, _tools(args), force=args.force, write_md=not args.no_md)
    for t, d in rep.per_tool.items():
        print(f"  {t:12s} units={d['units']:4d} parsed={d['parsed']:4d} written={d['written']:4d} errors={d['errors']}")
    print(f"units={rep.units} skipped(unchanged source)={rep.skipped_unchanged_source} parsed={rep.parsed} "
          f"sessions written={rep.sessions_written} unchanged={rep.sessions_unchanged} "
          f"norm written={rep.norm_written} md written={rep.md_written} md removed={rep.md_removed} "
          f"manifest written={rep.manifest_written} index copied={rep.index_copied} in {rep.seconds}s")
    if rep.routed_out:
        print(f"not stored here (other profile or held): {rep.routed_out}")
    for g in rep.stale_exports:
        print("  WARNING stored earlier but no longer routed here:", g)
    if rep.changed_gids and len(rep.changed_gids) <= 10:
        print("  changed:", ", ".join(rep.changed_gids))
    for e in rep.errors:
        print("  ERROR", e)
    return 1 if rep.errors else 0


def cmd_reindex(args) -> int:
    from .sync import reindex_from_norm
    cfg = _cfg(args)
    n = reindex_from_norm(cfg, all_machines=not args.this_machine)
    print(f"rebuilt {cfg.index_db} from {n} norm sessions")
    return 0


def cmd_audit(args) -> int:
    from .audit import run_audit
    cfg = _cfg(args)
    rep = run_audit(cfg, include_norm=not args.md_only, all_machines=args.all_machines)
    print(f"scanned {rep.files_scanned} files ({human(rep.bytes_scanned)} of text)")
    print(f"unredacted leaks: {len(rep.leaks)}  {dict(rep.by_label) if rep.leaks else ''}")
    for f, label, masked in rep.leaks[: args.show]:
        print(f"  {label:18s} {masked:16s} {f}")
    if rep.home_path_hits:
        print(f"warning: {rep.home_path_hits} absolute home-path occurrences (normalize_home should make this 0)")
    return 0 if rep.ok else 1


def cmd_stats(args) -> int:
    cfg = _cfg(args)
    con = connect_read(cfg.index_db)
    print(f"{'tool':12s} {'sess':>5s} {'msgs':>6s} {'tools':>6s} {'tok_in':>12s} {'tok_out':>10s} {'cache_rd':>13s} "
          f"{'429':>4s} {'err':>4s}  first → last")
    for row in con.execute(
            "SELECT tool, count(*), sum(n_messages), sum(n_tool_calls), sum(tokens_in), sum(tokens_out), "
            "sum(tokens_cache_read), sum(error_429_count), sum(error_count), min(started_at), max(ended_at) "
            "FROM sessions GROUP BY tool ORDER BY tool"):
        t, n, m, tc, ti, to, cr, e4, er, a, b = row
        print(f"{t:12s} {n:5d} {m or 0:6d} {tc or 0:6d} {ti or 0:12,d} {to or 0:10,d} {cr or 0:13,d} {e4 or 0:4d} {er or 0:4d}"
              f"  {(a or '')[:10]} → {(b or '')[:10]}")
    print("\nmodels (assistant steps / sessions):")
    for tool, model, steps, sess in con.execute(
            "SELECT s.tool, m.model, count(*), count(distinct m.gid) FROM messages m JOIN sessions s ON s.gid=m.gid "
            "WHERE m.model IS NOT NULL GROUP BY s.tool, m.model ORDER BY s.tool, count(*) DESC"):
        print(f"  {tool:12s} {model:32s} steps={steps:6d} sessions={sess}")
    for tool, sm in con.execute("SELECT tool, primary_model FROM sessions WHERE primary_model IS NOT NULL AND gid NOT IN "
                                "(SELECT DISTINCT gid FROM messages WHERE model IS NOT NULL)"):
        print(f"  {tool:12s} {sm:32s} (session-level only)")
    print("\ndisk:")
    sizes = {
        "raw": dir_size(cfg.raw_dir) if cfg.raw_dir else 0,
        "norm": dir_size(cfg.norm_dir),
        "index (local)": sum(p.stat().st_size for p in cfg.index_db.parent.glob("sessions.db*")),
        "index (onedrive)": cfg.onedrive_index_db.stat().st_size if cfg.onedrive_index_db and cfg.onedrive_index_db.exists() else 0,
        "markdown repo (excl .git)": dir_size(cfg.archive_repo) if cfg.archive_repo else 0,
    }
    for k, v in sizes.items():
        print(f"  {k:26s} {human(v):>10s}  ({v:,} bytes)")
    return 0


def cmd_search(args) -> int:
    from . import index as idx
    cfg = _cfg(args)
    con = connect_read(cfg.index_db)
    roles = ("user", "assistant", "tool", "system") if args.all_roles else ("user", "assistant")
    engine, hits = idx.search(con, " ".join(args.query), limit=args.limit, tool=args.tool, engine=args.engine, roles=roles)
    if args.json:
        print(json.dumps({"engine": engine, "hits": hits}, ensure_ascii=False, indent=2))
        return 0
    print(f"engine={engine} hits={len(hits)}")
    for h in hits:
        print(f"- [{h['tool']}] {(h['ts'] or '')[:16]} {h['role']:9s} {h['title'][:50]!r} ({h['gid']})\n    {h['snippet'][:220]}")
    return 0


def cmd_show(args) -> int:
    from .render_md import render
    from .sync import norm_file, read_norm
    cfg = _cfg(args)
    con = connect_read(cfg.index_db)
    row = con.execute("SELECT gid, md_path, machine, tool, source_id FROM sessions WHERE gid=? OR gid LIKE ? OR session_hash LIKE ? LIMIT 2",
                      (args.gid, f"%{args.gid}%", f"{args.gid}%")).fetchall()
    if len(row) != 1:
        print(f"{'no' if not row else 'ambiguous'} match for {args.gid!r}")
        return 1
    gid, md, machine, tool, source_id = row[0]
    if md and cfg.archive_repo and (cfg.archive_repo / md).exists():
        print(cfg.archive_repo / md if args.path else (cfg.archive_repo / md).read_text())
        return 0
    # Markdown exists only on the computer that made it; the shared norm/ copy has every computer's sessions.
    norm = norm_file(cfg.norm_root / machine, tool, source_id)
    if not norm.exists():
        print(f"{gid}: no Markdown here and no copy at {norm}")
        return 1
    print(norm if args.path else render(read_norm(norm)))
    return 0


def cmd_telemetry(args) -> int:
    from .telemetry import build, to_csv
    from .adapters.antigravity import AntigravityAdapter
    cfg = _cfg(args)
    con = connect_read(cfg.index_db)
    unattributed = None
    try:
        ag = AntigravityAdapter(cfg)
        if ag.available():
            _, unattributed = ag.attribute_429()
    except Exception:
        unattributed = None
    obj = build(con, tool=args.tool, machine=args.machine, since=args.since,
                steps=not args.no_steps and not args.out.endswith(".csv"), unattributed_429=unattributed)
    out = Path(args.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix == ".csv":
        out.write_text(to_csv(obj))
    else:
        out.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    n_steps = sum(len(s.get("steps", [])) for s in obj["sessions"])
    print(f"wrote {out}: {obj['n_sessions']} sessions, {n_steps} steps "
          f"(validated: allowlisted fields only, zero free text)")
    return 0


def cmd_publish(args) -> int:
    from . import publish as pub
    from .audit import run_audit
    cfg = _cfg(args)
    repo = cfg.archive_repo
    if not repo or not repo.exists():
        print("no archive repo; run sync first")
        return 1

    def check(own_only: bool = False) -> None:
        def own(f: str) -> bool:
            parts = Path(f).relative_to(repo).parts
            return parts[1] == cfg.machine if parts[0] == "sessions" else parts[0] != "manifest.jsonl"
        bad = sorted({f for f, _label, _masked in run_audit(cfg, include_norm=False).leaks if not own_only or own(f)})
        if bad:
            raise pub.PublishError(f"audit found leaks in {len(bad)} files, refusing to publish: " + ", ".join(bad[:5]))

    # Before the commit, check this computer's sessions (their titles are in the manifest too). Another computer's
    # files may already be fixed in the remote, so the full check comes after the merge, before the push.
    check(own_only=True)
    sha = pub.commit(repo, args.message or f"sync: {cfg.machine}")
    print(f"commit: {sha or '(nothing to commit)'}")
    if args.create:
        print("created/verified private repo:", pub.create_private(repo, args.create, "Private AI session archive"))
    if args.push:
        print("pushed to private repo:", pub.push(repo, cfg.machine, check))
    return 0


def cmd_run(args) -> int:
    """backup + sync (+ audit) — the cron/launchd entry point."""
    rc = 0
    cfg = _cfg(args)
    if cfg.raw_dir:
        rc = cmd_backup(args)
    elif not cfg.keep_raw:
        print("raw backup skipped: keep_raw = false in config")
    else:
        print("raw backup skipped: onedrive disabled in config")
    if args.dry_run:
        print("dry run: sync and audit skipped")
        return rc
    rc |= cmd_sync(args)
    args.md_only, args.all_machines, args.show = False, False, 10
    rc |= cmd_audit(args)
    return rc


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="session-archiver", description="Archive, redact, index and search AI coding-agent sessions.")
    p.add_argument("--config", help="config.toml path (default ~/.config/session-archiver/config.toml)")
    p.add_argument("--version", action="version", version=__version__)
    sp = p.add_subparsers(dest="cmd", required=True)

    s = sp.add_parser("init", help="write a config file")
    s.add_argument("--machine", help="machine id (default: hostname)")
    s.add_argument("--profile", default="personal")
    s.add_argument("--onedrive", help='archive dir (default: auto-detected cloud folder or ~/AI-Session-Archive; "" disables raw/ cold backup)')
    s.add_argument("--no-raw", action="store_true", help="do not keep the Tier 0 raw backup (unredacted originals); norm/index/markdown only")
    s.add_argument("--raw", action="store_true", help="keep the Tier 0 raw backup even if the archive folder syncs to a cloud provider (default there is off)")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_init)

    sp.add_parser("doctor", help="check environment, config and sources").set_defaults(fn=cmd_doctor)

    s = sp.add_parser("scan", help="list detected sources (read-only)")
    s.add_argument("--tools")
    s.set_defaults(fn=cmd_scan)

    s = sp.add_parser("route", help="show routing between two profiles; review held sessions")
    s.add_argument("--review", metavar="FILE.csv", help="write held sessions with a blank decision column")
    s.add_argument("--apply", metavar="FILE.csv", help="record the filled-in decisions")
    s.set_defaults(fn=cmd_route)

    s = sp.add_parser("backup", help="raw cold backup to OneDrive raw/ (allowlisted, append-only)")
    s.add_argument("--tools")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_backup)

    s = sp.add_parser("sync", help="extract -> redact -> norm + index + markdown")
    s.add_argument("--tools")
    s.add_argument("--force", action="store_true", help="re-parse and rewrite everything")
    s.add_argument("--no-md", action="store_true")
    s.set_defaults(fn=cmd_sync)

    s = sp.add_parser("run", help="backup + sync + audit (for cron/launchd)")
    s.add_argument("--tools")
    s.add_argument("--force", action="store_true")
    s.add_argument("--no-md", action="store_true")
    s.add_argument("--dry-run", action="store_true", help="preview the backup only; skip sync and audit")
    s.set_defaults(fn=cmd_run)

    s = sp.add_parser("reindex", help="rebuild local index from norm/ (all machines -> cross-machine search)")
    s.add_argument("--this-machine", action="store_true")
    s.set_defaults(fn=cmd_reindex)

    s = sp.add_parser("audit", help="scan markdown + norm for unredacted secrets (exit 1 on leaks)")
    s.add_argument("--md-only", action="store_true")
    s.add_argument("--all-machines", action="store_true")
    s.add_argument("--show", type=int, default=20)
    s.set_defaults(fn=cmd_audit)

    sp.add_parser("stats", help="per-tool counts, tokens, models, disk usage").set_defaults(fn=cmd_stats)

    s = sp.add_parser("search", help="full-text search (unicode61 + trigram for CJK)")
    s.add_argument("query", nargs="+")
    s.add_argument("--tool")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--engine", choices=["auto", "fts", "trigram", "like"], default="auto")
    s.add_argument("--all-roles", action="store_true", help="also search tool results / system messages")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_search)

    s = sp.add_parser("show", help="print a session's markdown (by gid / id prefix / session_hash)")
    s.add_argument("gid")
    s.add_argument("--path", action="store_true", help="print the path only")
    s.set_defaults(fn=cmd_show)

    s = sp.add_parser("telemetry-export", help="anonymized usage/quota telemetry (JSON or CSV), zero text")
    s.add_argument("--out", required=True, help="path.json or path.csv")
    s.add_argument("--tool", help="agy|antigravity|claude|codex|cursor|cursor-cli|cursor-ide (comma list ok)")
    s.add_argument("--machine")
    s.add_argument("--since", help="YYYY-MM-DD")
    s.add_argument("--no-steps", action="store_true", help="omit per-step array (JSON)")
    s.set_defaults(fn=cmd_telemetry)

    s = sp.add_parser("publish", help="commit markdown repo; --create/--push to a PRIVATE GitHub repo")
    s.add_argument("--create", metavar="OWNER/NAME", help="create (if missing) a PRIVATE repo and set origin")
    s.add_argument("--push", action="store_true", help="push (only after verifying isPrivate=true)")
    s.add_argument("-m", "--message")
    s.set_defaults(fn=cmd_publish)
    return p


def main(argv=None) -> int:
    from .publish import PublishError
    args = build_parser().parse_args(argv)
    try:
        rc = args.fn(args) or 0
        sys.stdout.flush()
        return rc
    except BrokenPipeError:  # reader closed early, e.g. `show ... | head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except (PublishError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
