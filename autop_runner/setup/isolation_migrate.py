"""Adopt the container agent account without exposing the runner credential."""

from __future__ import annotations

import os
import pathlib
import stat
import subprocess
from collections.abc import Callable

from autop_runner import credstore
from autop_runner.setup import container
from autop_runner.setup.layout import Spot, agent_uid, make_private, write_private

MARKER = "agent-account-migrated"
LEGACY_CREDENTIAL = "runner-credential.json"

_OWNERSHIP_SCRIPT = """\
set -eu
chown -R "$1:$2" /migration/agent-home /migration/codex-home
chmod -R g+rwX /migration/agent-home /migration/codex-home
find /migration/repos -ignore_readdir_race -type d -name .git -prune \
  -print | while IFS= read -r dotgit; do
  repo="${dotgit%/.git}"
  git -c "safe.directory=$repo" -C "$repo" config core.sharedRepository group
done
"""


class MigrationError(RuntimeError):
    pass


def _make_group_writable(root: pathlib.Path) -> None:
    """Apply ``g+rwX`` without making a disappearing worktree fatal.

    The host owns its clones, so doing this on the host avoids a long recursive
    chmod through the engine's bind-mount implementation. A missing entry is an
    expected race with worktree cleanup; every other filesystem error remains
    a setup failure.
    """

    def chmod(path: pathlib.Path) -> None:
        try:
            current = path.stat(follow_symlinks=False)
            if stat.S_ISLNK(current.st_mode):
                return
            mode = stat.S_IMODE(current.st_mode) | stat.S_IRGRP | stat.S_IWGRP
            if stat.S_ISDIR(current.st_mode) or current.st_mode & 0o111:
                mode |= stat.S_IXGRP
            os.chmod(path, mode, follow_symlinks=False)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise MigrationError(
                f"cannot make {path} usable by the agent account: {exc}"
            ) from exc

    def walk_error(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            raise MigrationError(
                f"cannot walk {root} for the agent account: {exc}"
            ) from exc

    for directory, _dirs, files in os.walk(root, onerror=walk_error):
        chmod(pathlib.Path(directory))
        for name in files:
            chmod(pathlib.Path(directory) / name)


def credential_path(spot: Spot) -> pathlib.Path:
    """The host credential, or its restored legacy location after rollback."""
    legacy = spot.state / LEGACY_CREDENTIAL
    return (
        spot.credential if spot.credential.exists() or not legacy.exists() else legacy
    )


def _credential(path: pathlib.Path) -> credstore.Credential:
    try:
        return credstore.load(path, env={})
    except (OSError, ValueError, KeyError, TypeError, credstore.CredentialError) as exc:
        raise MigrationError(f"cannot read the runner credential at {path}") from exc


def _move_credential(source: pathlib.Path, target: pathlib.Path) -> bool:
    """Move one credential safely; tolerate a completed half of a prior move."""
    if not source.exists():
        return False
    source_credential = _credential(source)
    if target.exists():
        if _credential(target) != source_credential:
            raise MigrationError(
                f"runner credentials at {source} and {target} do not match"
            )
        try:
            source.unlink()
        except OSError as exc:
            raise MigrationError(
                f"cannot remove the old runner credential at {source}"
            ) from exc
    else:
        make_private(target.parent)
        try:
            os.replace(source, target)
        except OSError as exc:
            raise MigrationError(
                f"cannot move the runner credential from {source} to {target}"
            ) from exc
        os.chmod(target, 0o600)
    return True


def write_runner_env(spot: Spot) -> None:
    """Write the Docker-only credential environment beside the host credential."""
    if spot.runner_env is None:
        return
    write_credential_env(spot.runner_env, _credential(spot.credential))


def write_credential_env(path: pathlib.Path, credential: credstore.Credential) -> None:
    """Share setup's host-only Docker handoff with manual enrollment."""
    if any(
        "\n" in value or "\r" in value for value in (credential.url, credential.token)
    ):
        raise MigrationError(
            "the runner credential cannot be represented in an env file"
        )
    write_private(
        path,
        f"{credstore.ENV_URL}={credential.url}\n"
        f"{credstore.ENV_TOKEN}={credential.token}\n",
    )


def migrate_credential(spot: Spot) -> None:
    """Move a legacy credential before setup decides whether to enroll."""
    moved = _move_credential(spot.state / LEGACY_CREDENTIAL, spot.credential)
    if moved or spot.credential.exists():
        write_runner_env(spot)


def migrate(
    spot: Spot,
    *,
    image_ref: str,
    repos_dir: pathlib.Path,
    uid: int,
    gid: int,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    """Move the credential and make persistent state usable by the agent uid."""
    assert spot.agent_home is not None and spot.codex_home is not None
    migrate_credential(spot)

    marker = spot.host_state / MARKER
    if marker.exists() and spot.agent_home.exists() and spot.codex_home.exists():
        return
    for directory in (spot.agent_home, spot.codex_home):
        if not directory.exists():
            make_private(directory)
    repos_dir.mkdir(parents=True, exist_ok=True)
    _make_group_writable(repos_dir)
    argv = [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--user",
        "0:0",
        "--cap-drop",
        "ALL",
        "--cap-add",
        "CHOWN",
        "--cap-add",
        "FOWNER",
        "--cap-add",
        "DAC_OVERRIDE",
        "--entrypoint",
        "sh",
        "-v",
        f"{spot.agent_home}:/migration/agent-home",
        "-v",
        f"{spot.codex_home}:/migration/codex-home",
        "-v",
        f"{repos_dir}:/migration/repos",
        image_ref,
        "-c",
        _OWNERSHIP_SCRIPT,
        "autop-isolation-migrate",
        str(agent_uid(uid)),
        str(gid),
    ]
    container.check(run, argv, what="agent account migration")
    write_private(marker, "1\n")


def undo(spot: Spot, previous_compose: pathlib.Path) -> None:
    """Restore the credential and clear isolation state for a legacy compose."""
    try:
        legacy_compose = "AUTOP_AGENT_UID:" not in previous_compose.read_text()
    except OSError as exc:
        raise MigrationError(f"cannot read {previous_compose.name}") from exc
    if not legacy_compose:
        return
    # Older runners never refresh this record; status must fall back to shared.
    (spot.state / "isolation.json").unlink(missing_ok=True)
    _move_credential(spot.credential, spot.state / LEGACY_CREDENTIAL)
    if spot.runner_env is not None:
        spot.runner_env.unlink(missing_ok=True)
    (spot.host_state / MARKER).unlink(missing_ok=True)
