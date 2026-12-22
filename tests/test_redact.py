import unittest

from helpers import *  # noqa: F401,F403
from session_archiver.redact import HomeNormalizer, find_leaks, redact, scrub

TRUE_POSITIVES = {
    "anthropic-key": "export ANTHROPIC_API_KEY=sk-ant-api03-Zx8kQ2mN4pR6tV8wY0aB2cD4eF6gH8iJ0kL2mN4p",
    "openai-key": "key: sk-proj-Abc123Def456Ghi789Jkl012Mno345Pqr678",
    "openrouter-key": "sk-or-v1-0123456789abcdef0123456789abcdef0123456789abcdef",
    "github-token": "GH_TOKEN=ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "aws-access-key": "aws_access_key_id = AKIAIOSFODNN7EXAMPLE",
    "google-api-key": "AIzaSyD-1234567890abcdefghijklmnopqrstu",
    "slack-token": "xoxb-" + "123456789012-123456789012-abcdefghijklmnop",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    "private-key": "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----",
    "bearer": "Authorization: Bearer abcdef0123456789ABCDEF0123456789xyz",
    "url-credentials": "git clone https://alice:hunter2secret@github.com/x/y.git",
    "secret-assignment": '"client_secret": "GOCSPX-a1B2c3D4e5F6g7H8i9J0k1L2m3"',
    "email": "contact me at someone.private@gmail.com please",
    "stripe-key": "sk_live_" + "51H8xYzAbCdEfGhIjKlMnOp",
    "hf-token": "hf_" + "abcdefghijklmnopqrstuvwxyzABCDEFGH",
    "google-oauth-secret": "client id ok, secret GOCSPX-a1B2c3D4e5F6g7H8i9J0k1L2",
    "phone": "call me at (858) 555-0142 tomorrow",
}

MORE_TRUE_POSITIVES = [
    "Phone: +1 858-555-0142",
    "phone: \"646 555 0186\"",
    "手机：+86 138 1234 5678",
    r'{\"client_secret\": \"Zk3pQ9vX2mL7nR4tY8wB1cD6\"}',  # JSON-escaped inside a tool input
    r'"content": "Jane Doe\n619-555-0151\n"',  # escaped newline before a phone number
    r'"x": "line\nsk-ant-api03-Zx8kQ2mN4pR6tV8wY0aB2cD4eF6"',
    r'"x": "line\tsomeone.private@gmail.com"',
]

# Observed false positives from real sessions that must NOT be redacted.
FALSE_POSITIVES = [
    "cannot kill task \"f12b0d46/task-29\": task is not running",
    "task-12345678901234567890abcdef is done",
    "the mask-abcdefghijklmnopqrstuvwxyz layer",
    "max_tokens_per_user: 1000",
    "config.max_tokens_per_user = settings.max_tokens_per_user_default",
    "token = authHeader.replace('Bearer ', '')",
    "api_key = process.env.OPENAI_API_KEY",
    "password_manager_enabled: True",
    "CLIENT_SECRET = CONFIG_DIR / \"client_secret.json\"",
    "see disk-usage-report-generator-2026 for details",
    "image@2x.png and logo@3x.webp",
    "Co-Authored-By: Claude <noreply@anthropic.com>",
    "git@github.com:biomystery/session-archiver.git",
    "sha256 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "uuid 3f9a1c2e-5b7d-4e8f-9a0b-1c2d3e4f5a6b",
    "risk-assessment-framework-v2 and desk-reference",
    "Use the $OPENROUTER_API_KEY variable",
    "token: ${{ secrets.GITHUB_TOKEN }}",
    "released 2026-12-21 at 10:30, version 1.234.5678",
    "ip 192.0.2.106 and port 8080-9090",
    "order #3351 at 1234 Example Blvd",
    "serial 1234-5678-9012-3456 batch",
    "phase 858-412 incomplete",
]


class RedactTests(unittest.TestCase):
    def test_true_positives_redacted(self):
        for label, text in TRUE_POSITIVES.items():
            with self.subTest(label=label):
                leaks = find_leaks(text)
                self.assertTrue(leaks, f"{label} not detected in {text!r}")
                out = redact(text)
                self.assertIn("[REDACTED:", out)
                self.assertEqual(find_leaks(out), [], f"residual leak after redaction: {out!r}")

    def test_more_true_positives(self):
        for text in MORE_TRUE_POSITIVES:
            with self.subTest(text=text):
                self.assertTrue(find_leaks(text), text)
                self.assertEqual(find_leaks(redact(text)), [])

    def test_false_positives_untouched(self):
        for text in FALSE_POSITIVES:
            with self.subTest(text=text):
                self.assertEqual(find_leaks(text), [], f"false positive: {find_leaks(text)}")
                self.assertEqual(redact(text), text)

    def test_idempotent(self):
        text = "\n".join(TRUE_POSITIVES.values())
        once = redact(text)
        self.assertEqual(redact(once), once)

    def test_partial_group_redaction_keeps_key_name(self):
        out = redact('password = "Xk9#mP2vL8qR4tW7zN1c"'.replace("#", "Z"))
        self.assertTrue(out.startswith("password = "))
        self.assertIn("[REDACTED:secret-assignment]", out)

    def test_email_used_as_filename(self):
        self.assertTrue(find_leaks("credentials/someone.private@gmail.com.json"))
        self.assertNotIn("someone.private", redact("ls creds/someone.private@gmail.com.json"))
        self.assertEqual(find_leaks("icon@2x.png"), [])

    def test_custom_terms(self):
        from session_archiver.redact import set_extra_terms
        try:
            set_extra_terms(["myhandle42"])
            self.assertEqual(redact("host  myhandle42@  macOS"), "host  [REDACTED:custom]@  macOS")
            self.assertEqual(redact("MyHandle42 logged in"), "[REDACTED:custom] logged in")
            self.assertEqual(redact("notmyhandle42x"), "notmyhandle42x")
            self.assertTrue(find_leaks("login user myhandle42"))
            self.assertEqual(redact(r"a\nmyhandle42 b"), r"a\n[REDACTED:custom] b")
        finally:
            set_extra_terms([])

    def test_other_users_home(self):
        for text, want in [
            ("ls /Users/someoneelse/project", "ls /Users/[REDACTED:user]/project"),
            ("file:///home/abc123/x", "file:///home/[REDACTED:user]/x"),
            (r'"a\n/Users/someoneelse"', r'"a\n/Users/[REDACTED:user]"'),
            ("projects/-Users-someoneelse-code/a.jsonl", "projects/-Users-[REDACTED:user]-code/a.jsonl"),
        ]:
            with self.subTest(text=text):
                self.assertTrue(find_leaks(text))
                self.assertEqual(redact(text), want)
                self.assertEqual(find_leaks(want), [])
        for text in ("https://example.com/home/20250423683527", "/Users/Shared/x", "/Users/<name>/x"):
            self.assertEqual(redact(text), text)
        self.assertEqual(scrub("/Users/tester/a /Users/other/b", HomeNormalizer("/Users/tester")),
                         "~/a /Users/[REDACTED:user]/b")

    def test_home_normalization(self):
        h = HomeNormalizer("/Users/tester")
        self.assertEqual(h("cd /Users/tester/code && ls"), "cd ~/code && ls")
        self.assertEqual(h("file:///Users/tester/x"), "file://~/x")
        self.assertEqual(h("projects/-Users-tester-code/abc.jsonl"), "projects/-~-code/abc.jsonl")
        self.assertEqual(h("/Users/testerX/other"), "/Users/testerX/other")  # different user untouched
        self.assertEqual(h("/Users/tester"), "~")

    def test_allowed_user_cut_by_truncation_is_not_a_leak(self):
        from session_archiver.redact import find_leaks
        self.assertEqual(find_leaks("/home/ubu\n… [truncated 9 chars]"), [])
        self.assertEqual(len(find_leaks("/home/alic\n… [truncated 9 chars]")), 1)
        self.assertEqual(len(find_leaks("/home/ubu/x")), 1)


if __name__ == "__main__":
    unittest.main()
