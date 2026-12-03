"""Scoped cleanup of Docker resources owned by the Autop runner."""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
import re
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from autop_runner import load
from autop_runner.setup.layout import Spot

IMAGE = "ghcr.io/autop-dev/runner"
LABEL = "org.opencontainers.image.source=https://github.com/autop-dev/runner"
PROJECT = "com.docker.compose.project=autop-runner"
LOW_ENGINE_BYTES = 10 * 1024**3
_IMAGE_LS = ("docker", "image", "ls", "--digests", "--format", "{{json .}}", "--filter", f"reference={IMAGE}")  # fmt: skip  # noqa: E501
_CONTAINER_LS = ("docker", "container", "ls", "-a", "--filter", f"label={PROJECT}", "--filter", "status=exited", "--format", "{{.ID}}")  # fmt: skip  # noqa: E501
_PRUNE = ("docker", "image", "prune", "-f", "--filter", "dangling=true", "--filter", f"label={LABEL}")  # fmt: skip  # noqa: E501
_DF = ("docker", "system", "df", "--format", "{{json .}}")
_ID = re.compile(r"^(?:sha256:)?[0-9a-f]{12,64}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_GUARD = f"{IMAGE}:autop-hygiene-protected-"
_HELPER = "helper.json"
_LOCK = "hygiene.lock"
UPGRADE_LOCK = "upgrade.lock"
HELPER_LOCK = "helper.lock"
_LOCAL_LOCK = threading.Lock()


@dataclass(frozen=True)
class Image:
    id: str
    tag: str
    digest: str
    size: int


@dataclass
class Plan:
    remove: list[Image]
    keep: list[tuple[Image, str]]
    containers: list[str]
    prune_dangling: bool = True
    guard_anchor: str | None = None
    prune_skip_reason: str | None = None


@dataclass
class Result:
    removed: list[str]
    freed: int
    kept: list[str]
    failed: list[str]


def _run(run: Callable[..., Any], argv: tuple[str, ...]) -> subprocess.CompletedProcess:
    if not argv_allowed(argv):
        raise ValueError(f"refused unsafe Docker argv: {argv[:3]}")
    return run(list(argv), capture_output=True, text=True, check=False, timeout=30)


def _pinned(spot: Spot) -> str | None:
    if spot.compose is None:
        return None
    try:
        found = re.search(
            r"""^\s*image:\s*(?:'([^']+)'|"([^"]+)"|([^\s#]+))\s*(?:#.*)?$""",
            spot.compose.read_text(),
            re.MULTILINE,
        )
    except OSError:
        return None
    return next((part for part in found.groups() if part is not None), None) if found else None  # fmt: skip  # noqa: E501


def _matches(reference: Any, image: Image) -> bool:
    if not isinstance(reference, str):
        return False
    if reference == f"{IMAGE}:{image.tag}" or (
        image.tag == "latest" and reference == IMAGE
    ):
        return True
    if "@" in reference:
        return reference.rsplit("@", 1)[-1] == image.digest
    reference_id = reference.removeprefix("sha256:")
    image_id = image.id.removeprefix("sha256:")
    return bool(
        _ID.fullmatch(reference)
        and _ID.fullmatch(image.id)
        and (reference_id.startswith(image_id) or image_id.startswith(reference_id))
    )


def _same_image_id(left: str, right: str) -> bool:
    left = left.removeprefix("sha256:")
    right = right.removeprefix("sha256:")
    return bool(_ID.fullmatch(left) and _ID.fullmatch(right)) and (
        left.startswith(right) or right.startswith(left)
    )


def _image(row: dict[str, str]) -> Image:
    return Image(row["ID"], row["Tag"], row["Digest"], load.parse_docker_size(row["Size"]))  # fmt: skip  # noqa: E501


def _runner_reference(reference: Any) -> bool:
    if not isinstance(reference, str):
        return False
    if _ID.fullmatch(reference):
        return True
    if reference.startswith(f"{IMAGE}@"):
        return bool(_DIGEST.fullmatch(reference.removeprefix(f"{IMAGE}@")))
    if reference.startswith(f"{IMAGE}:"):
        return bool(_TAG.fullmatch(reference.removeprefix(f"{IMAGE}:")))
    return reference == IMAGE


def _guard_reference(reference: str) -> bool:
    return reference.startswith(_GUARD) and bool(
        _ID.fullmatch(reference.removeprefix(_GUARD))
    )


def _guard(image_id: str) -> str:
    """One tag for Docker's short listing ID and full inspection ID."""
    image_id = image_id.removeprefix("sha256:")
    if not _ID.fullmatch(image_id):
        raise ValueError("invalid Docker image ID")
    return f"{_GUARD}{image_id[:12]}"


def _inspect(run: Callable[..., Any], reference: Any) -> Image | None:
    if not _runner_reference(reference):
        return None
    done = _run(
        run,
        ("docker", "image", "inspect", reference, "--format", "{{json .}}"),
    )
    if done.returncode:
        return None
    try:
        row = json.loads(done.stdout)
        image_id = row["Id"]
        if not _ID.fullmatch(image_id):
            return None
        tags = row.get("RepoTags") or []
        digests = row.get("RepoDigests") or []
        tag = next(
            (
                item.removeprefix(f"{IMAGE}:")
                for item in tags
                if item.startswith(f"{IMAGE}:")
            ),
            "<none>",
        )
        digest = next(
            (
                item.removeprefix(f"{IMAGE}@")
                for item in digests
                if item.startswith(f"{IMAGE}@")
            ),
            "<none>",
        )
        return Image(image_id, tag, digest, int(row["Size"]))
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def plan(spot: Spot, helper_json: dict[str, Any], *, run=subprocess.run) -> Plan:
    listed = _run(run, _IMAGE_LS)
    rows = map(json.loads, (listed.stdout or "").splitlines())
    images = [] if listed.returncode else [_image(row) for row in rows]
    previous = helper_json.get("previous")
    previous = previous.get("image") if isinstance(previous, dict) else None
    pinned = _pinned(spot)
    current_resolved = pinned is not None and any(
        _matches(pinned, image) for image in images
    )
    previous_listed = previous is None or any(
        _matches(previous, image) for image in images
    )
    unique: dict[str, tuple[Image, str | None]] = {}
    for image in images:
        if not current_resolved:
            reason = (
                "previous" if _matches(previous, image) else "current image unresolved"
            )
        elif _matches(pinned, image):
            reason = "pinned"
        else:
            reason = "previous" if _matches(previous, image) else None
        if image.id not in unique or reason:
            unique[image.id] = image, reason
    previous_image = _inspect(run, previous)
    previous_resolved = previous_listed or previous_image is not None
    if previous_image is not None:
        known_id = next(
            (
                image_id
                for image_id in unique
                if _same_image_id(image_id, previous_image.id)
            ),
            None,
        )
        known = unique.get(known_id) if known_id is not None else None
        if known is None:
            unique[previous_image.id] = previous_image, "previous"
        elif known[1] != "pinned":
            unique[known_id] = known[0], "previous"
    keep = [(image, reason) for image, reason in unique.values() if reason]
    remove = [image for image, reason in unique.values() if not reason]
    guard_anchor = next(
        (
            image.id
            for image in images
            if _matches(pinned, image)
            and image.tag != "<none>"
            and not image.tag.startswith("autop-hygiene-protected-")
        ),
        None,
    )
    containers = _run(run, _CONTAINER_LS)
    ids = (containers.stdout or "").split() if not containers.returncode else []
    return Plan(
        remove,
        keep,
        ids,
        current_resolved and previous_resolved,
        guard_anchor,
        (
            "current image unresolved"
            if not current_resolved
            else "previous image unresolved"
            if not previous_resolved
            else None
        ),
    )


def _reason(done: subprocess.CompletedProcess) -> str:
    lines = [line.strip() for line in f"{done.stdout or ''}\n{done.stderr or ''}".splitlines() if line.strip()]  # fmt: skip  # noqa: E501
    return (lines[-1] if lines else f"docker exited {done.returncode}")[:200]


def _docker_used(run: Callable[..., Any]) -> int | None:
    done = _run(run, _DF)
    if done.returncode:
        return None
    try:
        sizes = [
            load.parse_docker_size(row["Size"])
            for line in (done.stdout or "").splitlines()
            if line.strip()
            for row in [json.loads(line)]
            if row.get("Type") in {"Images", "Containers"}
        ]
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None
    return sum(sizes) if sizes else None


def apply(work: Plan, *, run=subprocess.run, log=lambda _message: None) -> Result:
    measure = bool(work.remove or work.containers)
    before = _docker_used(run) if measure else None
    removed, prune_freed = [], 0
    kept = [f"{image.tag}: {reason}" for image, reason in work.keep]
    failed = []
    protected = {image.id: image for image, _reason in work.keep}
    for image in work.remove:
        done = _run(run, ("docker", "image", "rm", image.id))
        if done.returncode:
            kept.append(f"{image.tag}: {_reason(done)}")
            failed.append(image.id)
            protected[image.id] = image
        else:
            removed.append(image.tag)
            log(f"removed runner image {image.tag} ({image.id[:12]}, {image.size} bytes)")  # fmt: skip  # noqa: E501
    guarded = work.prune_dangling
    guards = []
    for image in protected.values():
        if not guarded:
            break
        guard = _guard(image.id)
        if f"{IMAGE}:{image.tag}" == guard:
            guards.append((image, guard))
            continue
        tagged = _run(run, ("docker", "image", "tag", image.id, guard))
        if tagged.returncode:
            failed.append(f"{image.id}: could not protect from dangling prune: {_reason(tagged)}")  # fmt: skip  # noqa: E501
            guarded = False
        else:
            guards.append((image, guard))
    if guarded:
        prune = _run(run, _PRUNE)
        if prune.returncode:
            failed.append(f"dangling images: {_reason(prune)}")
        else:
            removed += [line for line in (prune.stdout or "").splitlines() if line.lower().startswith("deleted:")]  # fmt: skip  # noqa: E501
            reclaimed = re.search(
                r"Total reclaimed space:\s*(.+)$", prune.stdout or "", re.MULTILINE
            )
            prune_freed = load.parse_docker_size(reclaimed.group(1)) if reclaimed else 0
    for image, guard in guards:
        if image.tag == "<none>" or _guard_reference(f"{IMAGE}:{image.tag}"):
            if work.guard_anchor is None:
                # Digest-only installs have no ordinary tag to receive this
                # temporary name. Keep the guard until the image becomes old.
                continue
            moved = _run(run, ("docker", "image", "tag", work.guard_anchor, guard))
            if moved.returncode:
                failed.append(f"{guard}: could not move protection tag: {_reason(moved)}")  # fmt: skip  # noqa: E501
                continue
        untagged = _run(run, ("docker", "image", "rm", guard))
        if untagged.returncode:
            failed.append(f"{guard}: could not remove protection tag: {_reason(untagged)}")  # fmt: skip  # noqa: E501
    for container_id in work.containers:
        done = _run(run, ("docker", "container", "rm", container_id))
        if done.returncode:
            failed.append(f"{container_id}: {_reason(done)}")
        else:
            removed.append(container_id)
    after = _docker_used(run) if measure else None
    freed = max(0, before - after) if before is not None and after is not None else prune_freed  # fmt: skip  # noqa: E501
    return Result(removed, freed, kept, failed)


@contextlib.contextmanager
def _upgrade_guard(spot: Spot, held: int | None, helper_held: int | None):
    # Exclude recovery as well as upgrades. Borrow locks already owned by
    # this helper, without unlocking them when its cleanup finishes.
    with contextlib.ExitStack() as stack:
        for name, owner in ((HELPER_LOCK, helper_held), (UPGRADE_LOCK, held)):
            fd = (
                os.dup(owner)
                if owner is not None
                else os.open(spot.host_state / name, os.O_RDWR | os.O_CREAT, 0o600)
            )
            stack.callback(os.close, fd)
            if owner is None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if name == UPGRADE_LOCK:
                    # Recovery reads a held lock as a live wizard PID. Clear
                    # any stale PID while helper.lock excludes that reader.
                    os.ftruncate(fd, 0)
        yield


def _protection(spot: Spot) -> dict[str, Any]:
    # Until recovery commits its metadata, the backups are the only record of
    # the rollback image. Suspend all cleanup, including manual entry points.
    if any(
        (spot.host_state / name).exists()
        for name in (
            "compose.yml.previous",
            "helper.json.previous",
            "backup.commit",
            "compose.yml.previous.tmp",
            "helper.json.previous.tmp",
        )
    ):
        raise ValueError("upgrade recovery backups are pending")
    try:
        record = json.loads((spot.host_state / _HELPER).read_text())
    except FileNotFoundError:
        # Installs without the helper have no previous-image record.
        return {}
    if not isinstance(record, dict):
        raise ValueError("helper.json is not an object")
    previous = record.get("previous")
    if previous is not None and (
        not isinstance(previous, dict) or not _runner_reference(previous.get("image"))
    ):
        raise ValueError("helper.json has an invalid previous image")
    return record


def run_pass(
    spot: Spot,
    *,
    run=subprocess.run,
    log=lambda _message: None,
    dry_run: bool = False,
    on_plan: Callable[[Plan], None] = lambda _plan: None,
    upgrade_lock: int | None = None,
    helper_lock: int | None = None,
) -> tuple[Plan, Result | None]:
    """Plan and apply one pass while excluding every other local entry point."""
    spot.host_state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _LOCAL_LOCK:
        fd = os.open(spot.host_state / _LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd) as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                with contextlib.ExitStack() as stack:
                    try:
                        stack.enter_context(
                            _upgrade_guard(spot, upgrade_lock, helper_lock)
                        )
                        helper_json = _protection(spot)
                    except (OSError, ValueError) as exc:
                        reason = (
                            "protection state unavailable or upgrade busy "
                            f"({type(exc).__name__})"
                        )
                        work = Plan([], [], [], False, prune_skip_reason=reason)
                        on_plan(work)
                        log(f"Docker hygiene skipped: {reason}")
                        return work, None if dry_run else Result([], 0, [], [reason])
                    work = plan(spot, helper_json, run=run)
                    on_plan(work)
                    result = None if dry_run else apply(work, run=run, log=log)
                    return work, result
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def summary(result: Result) -> dict[str, Any]:
    return {"at": datetime.datetime.now(datetime.UTC).isoformat(), "removed": len(result.removed), "freed": result.freed, "kept": result.kept[:20]}  # fmt: skip  # noqa: E501


def argv_allowed(argv: list[str] | tuple[str, ...]) -> bool:
    command = tuple(argv)
    return (
        command in (_IMAGE_LS, _CONTAINER_LS, _PRUNE, _DF)
        or (
            len(command) == 4
            and command[:3]
            in (("docker", "image", "rm"), ("docker", "container", "rm"))
            and bool(_ID.fullmatch(command[3]) or _guard_reference(command[3]))
        )
        or (
            len(command) == 5
            and command[:3] == ("docker", "image", "tag")
            and bool(_ID.fullmatch(command[3]))
            and _guard_reference(command[4])
        )
        or (
            len(command) == 6
            and command[:3] == ("docker", "image", "inspect")
            and _runner_reference(command[3])
            and command[4:] == ("--format", "{{json .}}")
        )
    )
