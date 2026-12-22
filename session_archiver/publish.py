"""`publish`: commit the Markdown repo; optionally create/push a PRIVATE GitHub repo.

Hard rules (enforced in code):
  * repos are created only with `gh repo create --private`;
  * before ANY push, `gh repo view <repo> --json isPrivate` must report true;
  * never force-push; sessions pushed by other computers are merged in first;
  * refuse to commit raw/, norm/, *.db / *.sqlite files;
  * refuse to push if `audit` finds leaks or size limits are exceeded.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

MAX_REPO_BYTES = 100 * 1024 * 1024
MAX_FILE_BYTES = 5 * 1024 * 1024
FORBIDDEN = re.compile(r"(^|/)(raw|norm)/|\.(db|sqlite|sqlite3)(-wal|-shm)?$|sessions\.db")


class PublishError(RuntimeError):
    pass


def sh(args: list[str], cwd: Path | None = None, check: bool = True) -> str:
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise PublishError(f"{' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


def repo_is_private(slug: str) -> bool:
    out = sh(["gh", "repo", "view", slug, "--json", "isPrivate,url"])
    return json.loads(out).get("isPrivate") is True


def ensure_git(repo: Path) -> None:
    if not (repo / ".git").exists():
        sh(["git", "init", "-q", "-b", "main"], cwd=repo)


def check_tree(repo: Path) -> tuple[int, list[str]]:
    """-> (total bytes, problems) for files that would be committed."""
    files = sh(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=repo).splitlines()
    total, problems = 0, []
    for f in files:
        if FORBIDDEN.search(f):
            problems.append(f"forbidden path: {f}")
        p = repo / f
        if p.is_file():
            sz = p.stat().st_size
            total += sz
            if sz > MAX_FILE_BYTES:
                problems.append(f"file > 5 MB: {f} ({sz} bytes)")
    if total > MAX_REPO_BYTES:
        problems.append(f"repo > 100 MB ({total} bytes)")
    return total, problems


def commit(repo: Path, message: str) -> str | None:
    ensure_git(repo)
    _total, problems = check_tree(repo)
    if problems:
        raise PublishError("refusing to commit: " + "; ".join(problems))
    sh(["git", "add", "-A"], cwd=repo)
    if not sh(["git", "status", "--porcelain"], cwd=repo):
        return None
    sh(["git", "commit", "-q", "-m", message], cwd=repo)
    return sh(["git", "rev-parse", "HEAD"], cwd=repo)


def origin_slug(repo: Path) -> str | None:
    url = sh(["git", "remote", "get-url", "origin"], cwd=repo, check=False)
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url or "")
    return m.group(1) if m else None


def create_private(repo: Path, slug: str, description: str = "") -> str:
    """Create PRIVATE repo (if missing), set origin, verify isPrivate. Does not push."""
    exists = subprocess.run(["gh", "repo", "view", slug, "--json", "isPrivate"], capture_output=True, text=True)
    if exists.returncode != 0:
        args = ["gh", "repo", "create", slug, "--private"]
        if description:
            args += ["--description", description]
        sh(args)
    if not repo_is_private(slug):
        raise PublishError(f"{slug} is NOT private — refusing to continue")
    if not origin_slug(repo):
        sh(["git", "remote", "add", "origin", f"https://github.com/{slug}.git"], cwd=repo)
    elif origin_slug(repo) != slug:
        raise PublishError(f"origin points to {origin_slug(repo)}, expected {slug}")
    return slug


def _manifest_rows(text: str) -> dict[str, dict]:
    return {r["gid"]: r for r in map(json.loads, filter(str.strip, text.splitlines()))}


def merge_remote(repo: Path, branch: str, machine: str) -> bool:
    """Bring in what other computers pushed. Each writes only sessions/<machine>/, so the one shared file
    to reconcile is manifest.jsonl. -> True if a merge commit was made."""
    if not sh(["git", "ls-remote", "--heads", "origin", branch], cwd=repo):
        return False  # first push to an empty repo
    sh(["git", "fetch", "-q", "origin", branch], cwd=repo)
    theirs = sh(["git", "rev-parse", "FETCH_HEAD"], cwd=repo)
    if subprocess.run(["git", "merge-base", "--is-ancestor", theirs, "HEAD"], cwd=repo).returncode == 0:
        return False
    mpath = repo / "manifest.jsonl"
    ours = _manifest_rows(mpath.read_text(encoding="utf-8")) if mpath.exists() else {}
    remote = _manifest_rows(sh(["git", "show", f"{theirs}:manifest.jsonl"], cwd=repo, check=False))
    try:
        # unrelated histories: each computer starts its own archive before the first push
        sh(["git", "merge", "-q", "--no-commit", "--no-ff", "--allow-unrelated-histories",
            "-X", "ours", "-X", "no-renames", theirs], cwd=repo)
        # own rows from here, every other computer's rows from the remote
        rows = {**ours, **remote, **{g: r for g, r in ours.items() if r.get("machine") == machine}}
        rows = {g: r for g, r in rows.items() if (repo / r.get("path", "")).is_file()}
        mpath.write_text("".join(json.dumps(rows[g], ensure_ascii=False, sort_keys=True) + "\n" for g in sorted(rows)),
                         encoding="utf-8")
        _total, problems = check_tree(repo)
        if problems:
            raise PublishError("refusing to merge: " + "; ".join(problems))
        sh(["git", "add", "-A"], cwd=repo)
        sh(["git", "commit", "-q", "-m", f"merge: other computers into {machine}"], cwd=repo)
    except Exception:
        subprocess.run(["git", "merge", "--abort"], cwd=repo, capture_output=True)
        raise
    return True


def push(repo: Path, machine: str, audit) -> str:
    """`audit()` must raise PublishError on a leak; it runs on the merged tree, right before the push."""
    slug = origin_slug(repo)
    if not slug:
        raise PublishError("no GitHub origin configured (use --create OWNER/NAME)")
    if not repo_is_private(slug):
        raise PublishError(f"{slug} is NOT private — refusing to push")
    branch = sh(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)
    # large first pushes over HTTPS fail with "RPC failed; HTTP 400" at git's default buffer
    sh(["git", "config", "http.postBuffer", "524288000"], cwd=repo)
    merge_remote(repo, branch, machine)
    audit()
    sh(["git", "push", "-u", "origin", branch], cwd=repo)  # never --force
    return slug
