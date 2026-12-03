"""Decide whether an external-runtime push stays inside its scratch root."""

from __future__ import annotations

import subprocess
import sys

from autop_runner.credentials import push_refs
from autop_runner.credentials.git_wrapper import _literal_push_urls


def main(argv: list[str]) -> int:
    """Return zero only when every effective push URL is inside scratch."""
    if len(argv) < 3:
        return 1
    scratch, real, command, *args = argv
    if command != "push":
        return 1
    repository = push_refs.repository(args)
    if repository is None:
        return 1
    try:
        done = subprocess.run(
            [real, "remote", "get-url", "--push", "--all", repository],
            capture_output=True,
            text=True,
            check=False,
        )
        urls = (
            done.stdout.splitlines()
            if done.returncode == 0
            else _literal_push_urls(real, [], repository)
        )
    except OSError:
        return 1
    if urls is None:
        return 1
    return 0 if push_refs.inside_scratch(urls, scratch) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
