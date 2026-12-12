"""Where the installer puts things, and what it writes.

Pure rendering plus private writes: no subprocess, no network, so the shape of
every generated file is asserted in tests. The container and direct-host
layouts stay separate (D64) — a host `autop runner drain` must never signal a
pid recorded inside a container.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import string
from collections.abc import Mapping, Sequence

from autop_runner.config import SCHEMA_VERSION, MobileProfile, TestPostgres

ROOT = pathlib.Path("~/.autop").expanduser()
# The one directory a container engine must be able to see (`--home`): the
# runner's state in `runner/`, the clones in `repos/` by default. Mounting it,
# not `~`, is all an engine VM needs (spec 022 US2).
HOME = pathlib.Path("~/autop").expanduser()
# Where a container install before `--home` kept its state; the wizard moves it.
LEGACY_STATE = ROOT / "container"
# The commit identity an earlier release rendered into the state directory;
# the plane names the identity with each job now (spec 027), so setup removes it.
LEGACY_GITCONFIG_NAME = "gitconfig"
TEMPLATES = pathlib.Path(__file__).parent / "templates"
# A bare image ID, which is what `--build` has to pin with: an image built here
# has no registry digest until it is pushed, but its ID names exact bytes on
# this machine, so it pins at least as tightly. Compose accepts it in `image:`.
IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
DEFAULT_AGENT_UID = 1001


def agent_uid(runner_uid: int) -> int:
    """Keep the agent account distinct when the operator already uses 1001."""
    return (
        DEFAULT_AGENT_UID + 1 if runner_uid == DEFAULT_AGENT_UID else DEFAULT_AGENT_UID
    )


@dataclasses.dataclass(frozen=True)
class Spot:
    mode: str
    state: pathlib.Path
    config: pathlib.Path
    credential: pathlib.Path
    runner_env: pathlib.Path | None
    compose: pathlib.Path | None
    agent_home: pathlib.Path | None
    # Codex's own home, writable: `codex login` stores its login there and a
    # ChatGPT login refreshes by rewriting it (R009). Container mode only.
    codex_home: pathlib.Path | None = None
    root: pathlib.Path = ROOT

    @property
    def host_state(self) -> pathlib.Path:
        """Host execution records; never mounted into the runner container."""
        return (
            self.state.parent / "runner-host"
            if self.mode == "container"
            else self.state
        )


def layout(mode: str, *, root: pathlib.Path = ROOT, home: pathlib.Path = HOME) -> Spot:
    state = home / "runner" if mode == "container" else root
    host_state = state.parent / "runner-host" if mode == "container" else state
    return Spot(
        mode=mode,
        state=state,
        config=state / "runner.json",
        credential=host_state / "runner-credential.json",
        runner_env=host_state / "runner.env" if mode == "container" else None,
        compose=host_state / "compose.yml" if mode == "container" else None,
        root=root,
        agent_home=state / "agent-home" if mode == "container" else None,
        codex_home=state / "codex-home" if mode == "container" else None,
    )


def runner_json(
    *,
    name: str,
    max_concurrent_jobs: int,
    repos: Mapping[str, pathlib.Path],
    runtimes: Sequence[str],
    repos_dir: pathlib.Path | None = None,
    mobile: MobileProfile | None = None,
    test_postgres: TestPostgres | None = None,
) -> str:
    """The non-secret config, in the schema `RunnerConfig` validates. `repos_dir`,
    when given, lets the plane's `prepare_repo` jobs (D74) clone a policy repo
    onto this runner after it registers, without editing this file by hand."""
    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "labels": [],
        "max_concurrent_jobs": max_concurrent_jobs,
        "repos": {
            full_name: {"workspace": str(path)}
            for full_name, path in sorted(repos.items())
        },
    }
    if repos_dir is not None:
        payload["repos_dir"] = str(repos_dir)
    payload["runtimes"] = list(runtimes)
    if mobile is not None:
        payload["mobile"] = {
            "android_home": str(mobile.android_home),
            "java_home": str(mobile.java_home),
            "flutter": mobile.flutter,
        }
    if test_postgres is not None:
        payload["test_postgres"] = {"env": test_postgres.env}
    return json.dumps(payload, indent=2) + "\n"


def compose_yaml(
    spot: Spot,
    *,
    image_ref: str,
    repos_dir: pathlib.Path,
    uid: int,
    gid: int,
    agent_env: pathlib.Path,
    test_postgres: TestPostgres | None = None,
) -> str:
    """Render the compose file, refusing anything but an immutable image
    reference: a registry digest (`repo@sha256:…`) or a local image ID
    (`sha256:<64 hex>`, see `IMAGE_ID`). A tag can be re-pointed under a running
    install; neither of these can."""
    if "@sha256:" not in image_ref and not IMAGE_ID.match(image_ref):
        raise ValueError("the compose file pins the image by digest, not by tag")
    for mount in (spot.state, spot.agent_home, spot.codex_home, repos_dir):
        if mount is not None and spot.host_state.resolve().is_relative_to(
            mount.resolve()
        ):
            raise ValueError(
                "container mounts must not expose the host helper directory"
            )
    template = string.Template((TEMPLATES / "compose.yml.tmpl").read_text())
    return template.substitute(
        image_ref=image_ref,
        uid=uid,
        gid=gid,
        agent_uid=agent_uid(uid),
        agent_env=agent_env,
        runner_env=spot.runner_env,
        state=spot.state,
        agent_home=spot.agent_home,
        codex_home=spot.codex_home,
        repos_dir=repos_dir,
        **_test_postgres_parts(test_postgres),
    )


# control C99: the container runner's test PostgreSQL. A project network (the
# default bridge has no service DNS) keeps the runner's outbound HTTPS; the
# database joins only an `internal` network: no published port, no route out.
# tmpfs storage and fixed non-secret credentials: test suites drop and rebuild
# their schema, so it must never hold anything worth keeping.
TEST_POSTGRES_HOST = "test-postgres"
TEST_POSTGRES_USER = "autop"
TEST_POSTGRES_DB = "atc_test"
_TEST_POSTGRES_SERVICE = """\
  test-postgres:
    image: postgres:17
    restart: unless-stopped
    command: ["postgres", "-c", "max_connections=300", "-c", "fsync=off"]
    environment:
      POSTGRES_USER: autop
      POSTGRES_PASSWORD: autop
      POSTGRES_DB: atc_test
    tmpfs:
      - /var/lib/postgresql/data
    mem_limit: 1g
    networks: [testdb]
    security_opt: ["no-new-privileges:true"]
    healthcheck:
      test: ["CMD", "pg_isready", "-U", "autop", "-d", "atc_test"]
      interval: 5s
      timeout: 3s
      retries: 10

networks:
  egress: {}
  testdb:
    internal: true
"""


def test_postgres_url(host: str, port: int = 5432) -> str:
    return (
        f"postgresql://{TEST_POSTGRES_USER}:{TEST_POSTGRES_USER}@{host}:{port}/"
        f"{TEST_POSTGRES_DB}"
    )


def _test_postgres_parts(test_postgres: TestPostgres | None) -> dict[str, str]:
    if test_postgres is None:
        return {
            "test_postgres_environment": "",
            "runner_network": "    network_mode: bridge\n",
            "test_postgres_service": "",
        }
    url = test_postgres_url(TEST_POSTGRES_HOST)
    return {
        "test_postgres_environment": f'      {test_postgres.env}: "{url}"\n',
        "runner_network": (
            "    networks: [egress, testdb]\n"
            "    depends_on:\n"
            "      test-postgres:\n"
            "        condition: service_healthy\n"
        ),
        "test_postgres_service": _TEST_POSTGRES_SERVICE,
    }


def make_private(directory: pathlib.Path) -> None:
    """0700, created if missing. The explicit `chmod` is the point: `mkdir`'s
    mode is masked by the umask, and `parents=True` does not pass a mode to the
    parents it creates at all — which is how `~/.autop` stayed 0755 for a
    container-only install whose only writes went one level down."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)


def write_private(path: pathlib.Path, text: str) -> None:
    """0700 directory, 0600 file, atomic: never world-readable, not even
    briefly, and a failed write never truncates the previous file."""
    make_private(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
