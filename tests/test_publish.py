import contextlib
import io
import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import make_cfg, tmpdir
from session_archiver import cli, redact
from session_archiver import publish as pub


def repo_with_origin(url: str):
    repo = tmpdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", url], cwd=repo, check=True)
    return repo


class TestPublishGuards(unittest.TestCase):
    def test_origin_slug(self):
        for url in ("https://github.com/o/n.git", "git@github.com:o/n.git", "https://github.com/o/n"):
            self.assertEqual(pub.origin_slug(repo_with_origin(url)), "o/n")
        self.assertEqual(pub.origin_slug(repo_with_origin("https://github.com/o/o.github.io.git")), "o/o.github.io")

    def test_push_refuses_public_repo(self):
        repo, calls = repo_with_origin("https://github.com/o/n.git"), []
        real = pub.sh
        with mock.patch.object(pub, "repo_is_private", return_value=False), \
                mock.patch.object(pub, "sh", side_effect=lambda a, **k: calls.append(a) or real(a, **k)):
            with self.assertRaisesRegex(pub.PublishError, "NOT private"):
                pub.push(repo, "a", lambda: None)
        self.assertFalse([c for c in calls if "push" in c])

    def test_commit_refuses_raw_and_databases(self):
        for name in ("raw/a.jsonl", "norm/a.jsonl.gz", "sessions.db"):
            repo = repo_with_origin("https://github.com/o/n.git")
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text("x")
            with self.assertRaisesRegex(pub.PublishError, "forbidden path"):
                pub.commit(repo, "m")

    def test_computers_share_one_repo(self):
        remote = tmpdir()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main"], cwd=remote, check=True)
        repos = {}

        def save(m, name, text):
            repo = repos.get(m) or repos.setdefault(m, repo_with_origin(str(remote)))
            for k, v in (("user.name", m), ("user.email", f"{m}@example.invalid"), ("commit.gpgsign", "false")):
                subprocess.run(["git", "config", k, v], cwd=repo, check=True)
            rel = f"sessions/{m}/claude/{name}.md"
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text)
            (repo / "README.md").write_text("same everywhere\n")
            mpath = repo / "manifest.jsonl"
            rows = pub._manifest_rows(mpath.read_text()) if mpath.exists() else {}
            rows[name] = {"gid": name, "machine": m, "path": rel, "title": text}
            mpath.write_text("".join(json.dumps(rows[g]) + "\n" for g in sorted(rows)))
            pub.commit(repo, m)
            pub.push(repo, m, lambda: None)

        with mock.patch.object(pub, "origin_slug", return_value="o/n"), \
                mock.patch.object(pub, "repo_is_private", return_value=True):
            save("a", "a1", "one")
            save("b", "b1", "one")   # second computer, separate history
            save("c", "c1", "one")   # and a third
            save("a", "a1", "two")   # the first one updates a session
            save("b", "b2", "one")
        out = tmpdir() / "clone"
        subprocess.run(["git", "clone", "-q", str(remote), str(out)], check=True)
        titles = {g: (r["machine"], r["title"]) for g, r in pub._manifest_rows((out / "manifest.jsonl").read_text()).items()}
        self.assertEqual(titles, {"a1": ("a", "two"), "b1": ("b", "one"), "b2": ("b", "one"), "c1": ("c", "one")})
        self.assertEqual((out / "sessions/a/claude/a1.md").read_text(), "two")
        self.assertEqual(len(list(out.glob("sessions/*/claude/*.md"))), 4)

    def test_leak_from_one_computer_blocks_push_until_fixed_there(self):
        remote = tmpdir()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main"], cwd=remote, check=True)
        args = SimpleNamespace(message=None, create=None, push=True)

        def cfg_for(m):
            cfg = make_cfg(tmpdir())
            cfg.machine, cfg.archive_repo = m, repo_with_origin(str(remote))
            for k, v in (("user.name", m), ("user.email", f"{m}@example.invalid"), ("commit.gpgsign", "false")):
                subprocess.run(["git", "config", k, v], cwd=cfg.archive_repo, check=True)
            return cfg

        def save(cfg, text):
            rel = f"sessions/{cfg.machine}/claude/s.md"
            f = cfg.archive_repo / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
            (cfg.archive_repo / "manifest.jsonl").write_text(
                json.dumps({"gid": cfg.machine, "machine": cfg.machine, "path": rel, "title": text}) + "\n")

        def publish(cfg, terms=()):
            redact.set_extra_terms(list(terms))
            with mock.patch.object(cli, "_cfg", return_value=cfg), contextlib.redirect_stdout(io.StringIO()):
                return cli.cmd_publish(args)

        def head():
            return pub.sh(["git", "rev-parse", "main"], cwd=remote)

        a, b = cfg_for("a"), cfg_for("b")
        self.addCleanup(redact.set_extra_terms, [])
        with mock.patch.object(pub, "origin_slug", return_value="o/n"), \
                mock.patch.object(pub, "repo_is_private", return_value=True):
            save(b, "hello myhandle99")
            with self.assertRaisesRegex(pub.PublishError, "leaks"):
                publish(b, ["myhandle99"])  # own leak: refused before it is even committed
            self.assertNotEqual(subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=b.archive_repo,
                                               capture_output=True).returncode, 0)
            publish(b)  # b does not know the term, so it goes out
            before = head()
            save(a, "hello")
            with self.assertRaisesRegex(pub.PublishError, "sessions/b/"):
                publish(a, ["myhandle99"])
            self.assertEqual(head(), before)
            save(b, "hello [REDACTED]")
            publish(b, ["myhandle99"])
            self.assertEqual(publish(a, ["myhandle99"]), 0)  # the fix arrives with the merge
            self.assertNotEqual(head(), before)


if __name__ == "__main__":
    unittest.main()
