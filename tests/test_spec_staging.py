"""Whole-set installation and rollback, with adversarial local paths."""

import os

import pytest

from autop_runner.executor import spec_staging
from autop_runner.executor.implement import write_worktree_spec
from autop_runner.executor.spec_inputs import SpecInputError
from tests.test_spec_inputs import packet


def snapshot(root):
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


def test_declared_spec_inputs_stage_exactly_and_safely(tmp_path):
    files = packet()
    out = write_worktree_spec(tmp_path, files)
    assert out == tmp_path / ".autop/spec"
    assert snapshot(out) == {p: text.encode() for p, text in files.items()}
    assert (tmp_path / ".git/info/exclude").read_text().splitlines() == [".autop/"]
    write_worktree_spec(tmp_path, {"spec.md": "legacy"})
    assert snapshot(out) == {
        "spec.md": b"legacy",
        "plan.md": b"",
        "tasks.md": b"",
        "constitution.md": b"",
    }
    assert list(out.parent.iterdir()) == [out]  # stale declared files/temps removed
    assert (tmp_path / ".git/info/exclude").read_text().splitlines() == [".autop/"]


@pytest.mark.parametrize(
    "path",
    [
        ".autop",
        ".autop/spec",
        ".autop/spec/inputs",
        ".autop/spec/inputs/tower.svg",
        ".autop/spec/unlisted",
    ],
)
@pytest.mark.parametrize("dangling", [False, True])
def test_staging_refuses_symlinked_parents_and_destinations(tmp_path, path, dangling):
    wt = tmp_path / "wt"
    wt.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel").write_bytes(b"untouched")
    target = outside / "absent" if dangling else outside
    dest = wt / path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(target, target_is_directory=True)
    with pytest.raises((OSError, SpecInputError)):
        write_worktree_spec(wt, packet())
    assert snapshot(outside) == {"sentinel": b"untouched"}
    assert dest.is_symlink()


def test_invalid_packet_does_not_create_or_replace_a_set(tmp_path):
    out = write_worktree_spec(tmp_path, {"spec.md": "previous"})
    old = snapshot(out)
    files = packet()
    files["inputs/tower.svg"] += "bad"
    with pytest.raises(SpecInputError):
        write_worktree_spec(tmp_path, files)
    assert snapshot(out) == old
    assert list(out.parent.iterdir()) == [out]


def test_failed_install_restores_previous_complete_set(tmp_path, monkeypatch):
    out = write_worktree_spec(tmp_path, {"spec.md": "previous"})
    old = snapshot(out)
    rename = os.rename

    def fail_install(src, dst, **kw):
        if str(src).startswith(".spec-new-") and dst == "spec":
            raise OSError("simulated installation error")
        return rename(src, dst, **kw)

    monkeypatch.setattr(spec_staging.os, "rename", fail_install)
    with pytest.raises(OSError):
        write_worktree_spec(tmp_path, packet())
    assert snapshot(out) == old
    assert list(out.parent.iterdir()) == [out]


def test_failed_initial_install_leaves_no_partial_set(tmp_path, monkeypatch):
    monkeypatch.setattr(
        spec_staging.os,
        "rename",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("install failed")),
    )
    with pytest.raises(OSError):
        write_worktree_spec(tmp_path, packet())
    assert not (tmp_path / ".autop/spec").exists()
    assert not list((tmp_path / ".autop").iterdir())


def test_failed_write_keeps_previous_complete_set(tmp_path, monkeypatch):
    out = write_worktree_spec(tmp_path, {"spec.md": "previous"})
    old = snapshot(out)
    write = spec_staging._write

    def fail_file(fd, parts, data):
        if parts == ["tasks.md"]:
            raise OSError("disk full")
        return write(fd, parts, data)

    monkeypatch.setattr(spec_staging, "_write", fail_file)
    with pytest.raises(OSError):
        write_worktree_spec(tmp_path, packet())
    assert snapshot(out) == old
    assert list(out.parent.iterdir()) == [out]


def test_failed_rollback_preserves_the_backup_for_recovery(tmp_path, monkeypatch):
    out = write_worktree_spec(tmp_path, {"spec.md": "previous"})
    old = snapshot(out)
    rename = os.rename

    def fail(src, dst, **kw):
        if dst == "spec":
            raise OSError("installation and rollback refused")
        return rename(src, dst, **kw)

    monkeypatch.setattr(spec_staging.os, "rename", fail)
    with pytest.raises(SpecInputError, match="installation and rollback failed"):
        write_worktree_spec(tmp_path, packet())
    backups = list(out.parent.glob(".spec-old-*"))
    assert len(backups) == 1 and snapshot(backups[0]) == old
    assert not list(out.parent.glob(".spec-new-*"))


def test_parent_replaced_with_symlink_during_creation_is_not_followed(
    tmp_path, monkeypatch
):
    wt = tmp_path / "wt"
    wt.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    mkdir = os.mkdir

    def swap(name, *args, **kwargs):
        result = mkdir(name, *args, **kwargs)
        if name == ".autop":
            (wt / ".autop").rename(wt / "parked")
            (wt / ".autop").symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr(spec_staging.os, "mkdir", swap)
    with pytest.raises(OSError):
        write_worktree_spec(wt, packet())
    assert not list(outside.iterdir())


def test_existing_special_file_is_refused(tmp_path):
    out = write_worktree_spec(tmp_path, {"spec.md": "previous"})
    os.mkfifo(out / "fifo")
    with pytest.raises(SpecInputError, match="special file"):
        write_worktree_spec(tmp_path, packet())
    assert (out / "spec.md").read_text() == "previous"


@pytest.mark.parametrize("path", [".autop", ".autop/spec"])
def test_existing_non_directory_spec_is_refused(tmp_path, path):
    (tmp_path / path).parent.mkdir(exist_ok=True)
    (tmp_path / path).write_text("keep")
    with pytest.raises(OSError):
        write_worktree_spec(tmp_path, packet())
    assert (tmp_path / path).read_text() == "keep"
    assert not list(tmp_path.rglob(".spec-*"))
