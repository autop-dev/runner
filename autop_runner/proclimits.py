"""Process limits the runner sets once for itself and every job it spawns."""

from __future__ import annotations

import logging
import resource
import sys

from autop_runner.isolation import PR_SET_DUMPABLE, _prctl

log = logging.getLogger("autop.runner")


def disable_core_dumps() -> None:
    """A crashing child (a headless browser, node, a test binary) dumps
    `core` into its working directory, which is a job's worktree. The
    publication check then sees an untracked file and refuses to finish:
    web#85 lost a pre-review attempt to a `core` file (2026-10-10). The soft
    limit is inherited by every subprocess; the hard limit is left as is."""
    try:
        _, hard = resource.getrlimit(resource.RLIMIT_CORE)
        resource.setrlimit(resource.RLIMIT_CORE, (0, hard))
    except (OSError, ValueError) as exc:
        log.warning("could not disable core dumps: %s", exc)
    if sys.platform.startswith("linux"):
        try:
            _prctl(PR_SET_DUMPABLE, 0)
        except OSError as exc:
            log.warning("could not mark runner non-dumpable: %s", exc)
