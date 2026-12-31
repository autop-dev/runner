"""Install a validated spec set without following customer-worktree symlinks.

All filesystem operations below are relative to opened directories. The whole
new set is ready before the old one moves; a failed install restores the old
set before returning. The implement executor owns the worktree's busy lock.
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import secrets
import shutil
import stat
from collections.abc import Mapping

from autop_runner.executor.spec_inputs import SpecInputError

_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextlib.contextmanager
def _directory(name, *, parent=None, create=False):
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, mode=0o700, dir_fd=parent)
    fd = os.open(name, _FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _check_tree(fd):
    # Check the previous set too: even an old, undeclared symlink must never
    # be followed or silently accepted as a valid staged set.
    with os.scandir(fd) as entries:
        for entry in entries:
            mode = entry.stat(follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                with _directory(entry.name, parent=fd) as child:
                    _check_tree(child)
            elif not stat.S_ISREG(mode):
                raise SpecInputError(
                    "existing spec set contains a symlink or special file"
                )


def _write(fd, parts, data):
    if len(parts) > 1:
        with _directory(parts[0], parent=fd, create=True) as child:
            _write(child, parts[1:], data)
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    file_fd = os.open(parts[0], flags, 0o600, dir_fd=fd)
    with os.fdopen(file_fd, "wb") as stream:
        stream.write(data)


def _remove(parent, name):
    shutil.rmtree(name, dir_fd=parent)


def install_task_evidence(wt: pathlib.Path, evidence: bytes) -> str:
    """Stage overflow Solo evidence in the already excluded scratch directory."""
    # An exclusive, fresh filename avoids replacing tracked or stale content.
    name = f"task-{secrets.token_hex(16)}.md"
    with (
        _directory(wt) as root,
        _directory(".autop", parent=root, create=True) as parent,
    ):
        _write(parent, [name], evidence)
    return f".autop/{name}"


def install(wt: pathlib.Path, files: Mapping[str, bytes]) -> pathlib.Path:
    """Stage a byte set returned by validate_files; no remote reads or tokens.

    Fresh and backup names are unguessable and created exclusively. Retain a
    backup if rollback itself fails; never clean away the sole surviving set.
    """
    with (
        _directory(wt) as root,
        _directory(".autop", parent=root, create=True) as parent,
    ):
        try:
            with _directory("spec", parent=parent) as previous:
                _check_tree(previous)
        except FileNotFoundError:
            # A dangling symlink also raises ENOENT on some platforms;
            # lstat distinguishes it from a genuinely absent spec set.
            if os.path.lexists(wt / ".autop" / "spec"):
                raise SpecInputError("existing spec set is not a directory") from None
        fresh = ".spec-new-" + secrets.token_hex(16)
        backup = ".spec-old-" + secrets.token_hex(16)
        os.mkdir(fresh, mode=0o700, dir_fd=parent)
        moved = False
        try:
            with _directory(fresh, parent=parent) as staged:
                for path, data in files.items():
                    _write(staged, path.split("/"), data)
            # Reserve the backup name exclusively; never overwrite a
            # colliding file/directory, however unlikely its random name.
            os.mkdir(backup, mode=0o700, dir_fd=parent)
            try:
                os.rename("spec", backup, src_dir_fd=parent, dst_dir_fd=parent)
                moved = True
            except FileNotFoundError:
                os.rmdir(backup, dir_fd=parent)
            except BaseException:
                os.rmdir(backup, dir_fd=parent)
                raise
            try:
                os.rename(fresh, "spec", src_dir_fd=parent, dst_dir_fd=parent)
            except BaseException:
                if moved:
                    try:
                        os.rename(backup, "spec", src_dir_fd=parent, dst_dir_fd=parent)
                    except OSError:
                        raise SpecInputError(
                            "spec installation and rollback failed; previous set kept "
                            "under .autop/.spec-old-* for human recovery"
                        ) from None
                    moved = False
                raise
        finally:
            # Cleanup failure must not report failure after a successful
            # swap; all surviving artifacts remain excluded from Git.
            with contextlib.suppress(OSError):
                _remove(parent, fresh)
        if moved:
            with contextlib.suppress(OSError):
                _remove(parent, backup)
    return wt / ".autop" / "spec"
