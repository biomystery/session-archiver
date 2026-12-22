import subprocess
import unittest
from unittest import mock

from helpers import tmpdir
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
                pub.push(repo)
        self.assertFalse([c for c in calls if "push" in c])

    def test_commit_refuses_raw_and_databases(self):
        for name in ("raw/a.jsonl", "norm/a.jsonl.gz", "sessions.db"):
            repo = repo_with_origin("https://github.com/o/n.git")
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_text("x")
            with self.assertRaisesRegex(pub.PublishError, "forbidden path"):
                pub.commit(repo, "m")


if __name__ == "__main__":
    unittest.main()
