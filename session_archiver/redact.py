"""Secret / PII redaction and leak audit.

Design rules
- Every rule is a compiled regex with a stable label; replacements look like
  `[REDACTED:<label>]` so they are greppable and never re-match.
- Rules must anchor on token boundaries: `task-29`, `mask-…`, `disk-usage` must
  NOT trip the `sk-` rule; identifiers like `max_tokens_per_user` must NOT trip
  the generic secret-assignment rule (a value is required, and it must look
  like a credential: long, mixed character classes).
- The same rule set powers `audit`, so "redacted output passes audit" is a
  testable invariant.
"""
from __future__ import annotations

import math
import os
import re
from collections import Counter
from dataclasses import dataclass

ESC = r"(?<=\\[nrt])"  # an escaped \n \r \t (JSON inside tool inputs) also starts a token
B = r"(?:" + ESC + r"|(?<![A-Za-z0-9_\-]))"  # left token boundary
E = r"(?![A-Za-z0-9_\-])"  # right token boundary


@dataclass(frozen=True)
class Rule:
    label: str
    rx: re.Pattern
    group: int = 0  # which group holds the secret (0 = whole match)


def _r(label: str, pattern: str, group: int = 0, flags: int = 0) -> Rule:
    return Rule(label, re.compile(pattern, flags), group)


RULES: list[Rule] = [
    _r("private-key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
    _r("anthropic-key", B + r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    _r("openai-key", B + r"sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}" + E),
    _r("openrouter-key", B + r"sk-or-v1-[A-Za-z0-9]{32,}"),
    _r("github-token", B + r"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
    _r("gitlab-token", B + r"glpat-[A-Za-z0-9_\-]{20,}"),
    _r("aws-access-key", B + r"(?:AKIA|ASIA)[0-9A-Z]{16}" + E),
    _r("google-api-key", B + r"AIza[0-9A-Za-z_\-]{35}"),
    _r("google-oauth", B + r"ya29\.[0-9A-Za-z_\-]{20,}"),
    _r("slack-token", B + r"xox[abprs]-[0-9A-Za-z\-]{10,}"),
    _r("stripe-key", B + r"(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}"),
    _r("hf-token", B + r"hf_[A-Za-z0-9]{30,}"),
    _r("google-oauth-secret", B + r"GOCSPX-[A-Za-z0-9_\-]{20,}"),
    _r("supabase-key", B + r"(?:sb_secret_[A-Za-z0-9_\-]{20,}|sbp_[a-f0-9]{32,})"),
    _r("npm-token", B + r"npm_[A-Za-z0-9]{36}"),
    _r("jwt", B + r"eyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    _r("bearer", r"(?i)(?<![A-Za-z])(?:authorization:\s*)?bearer\s+([A-Za-z0-9_\-\.=+/]{20,})", 1),
    _r("url-credentials", r"(?i)\b[a-z][a-z0-9+\-.]*://[^\s:/@]{1,64}:([^\s@/]{3,128})@", 1),
    # key = value / "key": "value" where key names a credential and value looks like one
    _r(
        "secret-assignment",
        r"""(?ix)
        (?:(?<=\\[nrt])|(?<![A-Za-z0-9]))
        (?:api[_-]?key|apikey|secret(?:[_-]?key)?|client[_-]?secret|access[_-]?token|auth[_-]?token|
           refresh[_-]?token|private[_-]?key|password|passwd|pwd|token)
        \\*["']?\s*[:=]\s*\\*["']?
        ([A-Za-z0-9_\-\.+/=]{16,})
        """,
        1,
    ),
    # phone numbers: US/NANP with separators or (area) code, optional +1; +86 mobiles
    _r("phone", r"(?:" + ESC + r"|(?<![\w.\-/+]))(?:\+?1[ .\-]?)?(?:\(\d{3}\)\s?|\d{3}[ .\-])\d{3}[ .\-]\d{4}(?![\w.\-/])"),
    _r("phone", r"(?:" + ESC + r"|(?<![\w]))\+86[ \-]?1\d{2}[ \-]?\d{4}[ \-]?\d{4}(?!\d)"),
    _r("email", r"(?:" + ESC + r"|(?<![A-Za-z0-9._%+\-]))[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}(?![A-Za-z])"),
    # someone else's home dir (another account/machine); the current $HOME is already "~" by now.
    # Not preceded by a word char, so URL paths like example.com/home/123 are left alone.
    _r("user", r"(?:" + ESC + r"|(?<![\w.\-~]))/(?:Users|home)/([A-Za-z0-9_][A-Za-z0-9_.\-]*)", 1),
    _r("user", r"(?<![A-Za-z0-9])-Users-([A-Za-z0-9_.]+)", 1),  # Claude project slug form
]

# Home-dir names that are not a person.
USER_ALLOW = {"shared", "user", "username", "you", "me", "name", "yourname", "ubuntu", "runner"}

# Emails that are public / non-personal and safe to keep verbatim.
EMAIL_ALLOW = re.compile(
    r"(?i)^(?:noreply@anthropic\.com|noreply@github\.com|[^@]*@users\.noreply\.github\.com|"
    r"git@github\.com|git@gitlab\.com|[^@]*@example\.(?:com|org|net)|user@host|you@.*|name@.*)$"
)
# file-ish things the email regex can hit (e.g. "image@2x.png", "pkg@1.2.3")
EMAIL_FILEISH = re.compile(r"(?i)\.(?:png|jpe?g|gif|svg|webp|js|ts|css|md|json|lock)$")

REDACTED = re.compile(r"\[REDACTED:[a-z0-9\-]+\]")

_CUSTOM: list[Rule] = []


def set_extra_terms(terms) -> None:
    """User-specific literals to always redact (e.g. account handles), from config [redact].extra_terms."""
    _CUSTOM.clear()
    terms = sorted({t for t in (terms or []) if t and len(t) >= 3}, key=len, reverse=True)
    if terms:
        alt = "|".join(re.escape(t) for t in terms)
        _CUSTOM.append(_r("custom", r"(?i)(?:" + ESC + r"|(?<![A-Za-z0-9]))(?:" + alt + r")(?![A-Za-z0-9])"))


def _rules() -> list[Rule]:
    return RULES + _CUSTOM


def _entropy(s: str) -> float:
    c = Counter(s)
    n = len(s)
    return -sum(v / n * math.log2(v / n) for v in c.values())


def _looks_secret(v: str) -> bool:
    """Value-shape test for the generic assignment rule (kills most false positives)."""
    if REDACTED.search(v) or len(v) < 16:
        return False
    classes = sum(bool(re.search(p, v)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]"))
    if classes < 2:
        return False
    if re.fullmatch(r"[A-Za-z_]+", v):  # identifiers like max_tokens_per_user
        return False
    # dotted code references: authHeader.replace, process.env.OPENAI_API_KEY, self.token_store.get
    if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)+", v) and len(re.findall(r"\d", v)) < 3:
        return False
    if re.fullmatch(r"[a-z0-9_\-\.]+", v) and not re.search(r"\d.*\d.*\d", v):
        return False
    if "/" in v and v.count("/") >= 2:  # paths
        return False
    return _entropy(v) >= 3.0


def _accept(rule: Rule, m: re.Match) -> bool:
    val = m.group(rule.group)
    if REDACTED.fullmatch(val or ""):
        return False
    if rule.label == "secret-assignment":
        return _looks_secret(val)
    if rule.label == "email":
        if EMAIL_ALLOW.match(val):
            return False
        if EMAIL_FILEISH.search(val):
            # "image@2x.png" is a file; "me@gmail.com.json" is an email used as a filename
            base = val[: val.rfind(".")]
            return bool(re.fullmatch(r"[^@]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}", base))
        return True
    if rule.label == "user":
        return val.rstrip(".").lower() not in USER_ALLOW
    if rule.label == "url-credentials":
        return val.lower() not in {"password", "pass", "token", "secret", "xxx", "***", "<password>", "${password}"} and not val.startswith(("$", "<", "{"))
    return True


def _cut_allowed_user(text: str, m: re.Match) -> bool:
    """render_md truncated the text inside an allowed name: `/home/ubu` + truncation marker."""
    return (text.startswith("\n… [truncated ", m.end(1))
            and any(name.startswith(m.group(1).lower()) for name in USER_ALLOW))


def find_leaks(text: str) -> list[tuple[str, str]]:
    """Return [(label, matched_secret)] for un-redacted secrets in text."""
    out = []
    for rule in _rules():
        for m in rule.rx.finditer(text):
            if _accept(rule, m) and not (rule.label == "user" and _cut_allowed_user(text, m)):
                out.append((rule.label, m.group(rule.group)))
    return out


def redact(text: str) -> str:
    if not text:
        return text
    for rule in _rules():
        def sub(m: re.Match, rule: Rule = rule) -> str:
            if not _accept(rule, m):
                return m.group(0)
            if rule.group == 0:
                return f"[REDACTED:{rule.label}]"
            s, e = m.span(rule.group)
            base = m.start(0)
            g = m.group(0)
            return g[: s - base] + f"[REDACTED:{rule.label}]" + g[e - base:]
        text = rule.rx.sub(sub, text)
    return text


class HomeNormalizer:
    """Rewrite absolute home paths to ~ (also /Users/<me> encoded as -Users-<me>)."""

    def __init__(self, home: str | None = None):
        home = (home or os.path.expanduser("~")).rstrip("/")
        self.home = home
        user_part = home.strip("/").replace("/", "-")
        self._rx = re.compile(re.escape(home) + r"(?=/|\b|$)")
        self._rx_uri = re.compile(re.escape("file://" + home) + r"(?=/|\b|$)")
        self._rx_dash = re.compile(r"(?<![A-Za-z0-9])-" + re.escape(user_part) + r"(?=-|\b|$)")

    def __call__(self, text: str) -> str:
        if not text or self.home not in text and ("-" + self.home.strip("/").replace("/", "-")) not in text:
            return text
        text = self._rx_uri.sub("file://~", text)
        text = self._rx.sub("~", text)
        text = self._rx_dash.sub("-~", text)
        return text


def scrub(text: str, home: HomeNormalizer | None) -> str:
    # home first: the "user" rule redacts every home dir that is still absolute
    return redact(home(text) if home else text)
