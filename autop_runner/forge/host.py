"""GitHub host conventions shared by runner forge consumers."""

import re

WEB_BASE = "https://github.com/"
ORIGIN_RE = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<name>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
CREDENTIAL_HOST = "github.com"
CREDENTIAL_URL = "https://github.com"
REPO_PREFIXES = ("https://github.com/", "github.com/")


def push_url(repo: str) -> str:
    return f"https://github.com/{repo}"


def pull_head_ref(number: int) -> str:
    return f"refs/pull/{number}/head"


def review_head_ref(number: int, *, branch: str | None = None) -> str:
    return pull_head_ref(number) if branch is None else f"refs/heads/{branch}"
