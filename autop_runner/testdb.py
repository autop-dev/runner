"""The direct-host runner's disposable test PostgreSQL (control C99).

atc's store and race tests skip without `ATC_TEST_DATABASE_URL`; epic PRs run
no CI, so on atc#27 they ran nowhere until the final review found one that
crashed on its first run. With `test_postgres` in runner.json, `runner run`
keeps one `postgres:17` container up and exports its URL under the configured
name, and every job inherits it (`credentials/env.job_env` strips only
credential-shaped variables). Container installs get the same database from
their rendered compose file (`setup/layout.compose_yaml`) instead.

Disposable by construction: tmpfs storage, fixed non-secret credentials, a
port bound to 127.0.0.1 only. Concurrent jobs stay apart because suites name
their databases per job (atc `tests/conftest.session_dbname`).

Best effort: a host without a working Docker keeps running and its jobs' store
tests skip, as before. The runner never stops for it.
"""

from __future__ import annotations

import logging
import subprocess
import time
from collections.abc import Callable, MutableMapping

from autop_runner.config import TestPostgres
from autop_runner.setup.layout import test_postgres_url

log = logging.getLogger("autop.runner.testdb")

CONTAINER = "autop-test-postgres"
LABEL = "dev.autop.role=test-postgres"
IMAGE = "postgres:17"
# Outside the usual 5432/5433/5434 a developer's own databases take.
HOST_PORT = 54329
_TIMEOUT = 120
_READY_SECONDS = 60

Run = Callable[..., subprocess.CompletedProcess]


def run_argv() -> list[str]:
    return [
        "docker",
        "run",
        "-d",
        "--name",
        CONTAINER,
        "--label",
        LABEL,
        "--restart",
        "unless-stopped",
        "-e",
        "POSTGRES_USER=autop",
        "-e",
        "POSTGRES_PASSWORD=autop",
        "-e",
        "POSTGRES_DB=atc_test",
        "--tmpfs",
        "/var/lib/postgresql/data",
        "-p",
        f"127.0.0.1:{HOST_PORT}:5432",
        IMAGE,
        "-c",
        "max_connections=300",
        "-c",
        "fsync=off",
    ]


def _docker(run: Run, *args: str) -> subprocess.CompletedProcess:
    return run(
        ["docker", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=_TIMEOUT,
    )


def ensure(
    run: Run = subprocess.run, sleep: Callable[[float], None] = time.sleep
) -> str | None:
    """Start or create the container and wait until it accepts connections.
    The URL, or None (logged) when Docker cannot provide it."""
    try:
        state = _docker(run, "inspect", "-f", "{{.State.Running}}", CONTAINER)
        if state.returncode != 0:
            made = run(
                run_argv(),
                capture_output=True,
                text=True,
                check=False,
                timeout=_TIMEOUT,
            )
            if made.returncode != 0:
                log.warning("test postgres: docker run failed: %s", _last(made))
                return None
        elif state.stdout.strip() != "true":
            started = _docker(run, "start", CONTAINER)
            if started.returncode != 0:
                log.warning("test postgres: docker start failed: %s", _last(started))
                return None
        deadline = _READY_SECONDS
        while deadline > 0:
            ready = _docker(
                run, "exec", CONTAINER, "pg_isready", "-U", "autop", "-d", "atc_test"
            )
            if ready.returncode == 0:
                return test_postgres_url("127.0.0.1", HOST_PORT)
            sleep(1)
            deadline -= 1
        log.warning("test postgres: not ready after %ss", _READY_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("test postgres: docker unavailable: %s", exc)
    return None


def apply(
    test_postgres: TestPostgres | None,
    mode: str,
    environ: MutableMapping[str, str],
    *,
    provide: Callable[[], str | None] = ensure,
) -> str | None:
    """Export the URL for a direct-host runner that asked for one. A container
    runner's compose file sets it; an operator's own value is never replaced."""
    if test_postgres is None or mode != "direct-host":
        return None
    url = provide()
    if url is None:
        return None
    if environ.get(test_postgres.env):
        log.info("test postgres: %s already set; kept", test_postgres.env)
        return environ[test_postgres.env]
    environ[test_postgres.env] = url
    log.info("test postgres: %s exported to jobs", test_postgres.env)
    return url


def _last(done: subprocess.CompletedProcess) -> str:
    lines = [line for line in (done.stderr or done.stdout or "").splitlines() if line]
    return lines[-1][:300] if lines else f"exit {done.returncode}"
