import json
import os
import threading
import types

import pytest

from autop_runner.executor import ci_verdict


def _write(wt, text):
    ci_verdict.path(wt).parent.mkdir(exist_ok=True)
    ci_verdict.path(wt).write_text(text)


def test_an_absent_verdict_is_no_verdict_and_no_reason(tmp_path):
    assert ci_verdict.read(tmp_path) == (None, "")
    ci_verdict.clear(tmp_path)  # nothing to remove is fine


def test_tracked_uses_runner_git_env(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    (wt / ".git").mkdir(parents=True)
    seen = {}
    monkeypatch.setattr(ci_verdict.gitenv, "refuse_unsafe_local_config", lambda _: None)

    def run(*args, **kwargs):
        seen.update(kwargs["env"])
        return types.SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(ci_verdict.subprocess, "run", run)
    assert not ci_verdict.tracked(wt)
    assert seen["GIT_CONFIG_NOSYSTEM"] == "1"
    assert seen["GIT_CONFIG_VALUE_1"] == "/dev/null"


def test_a_valid_verdict_is_bounded_redacted_and_removed(tmp_path):
    _write(
        tmp_path,
        json.dumps(
            {
                "cause": "billing",
                "category": "spending_limit",
                "evidence": "x" * 900,
                "checks": [f"c{i}-" + "n" * 200 for i in range(30)],
            }
        ),
    )
    verdict, ignored = ci_verdict.read(tmp_path)
    assert ignored == ""
    assert verdict["cause"] == "billing" and verdict["category"] == "spending_limit"
    assert len(verdict["evidence"]) == ci_verdict.EVIDENCE_LIMIT
    assert len(verdict["checks"]) == ci_verdict.CHECKS_LIMIT
    assert all(len(c) == ci_verdict.CHECK_NAME_LIMIT for c in verdict["checks"])
    assert not ci_verdict.path(tmp_path).exists()


@pytest.mark.parametrize(
    "text, reason",
    [
        ("not json", "invalid: not a JSON object"),
        ('["infrastructure"]', "invalid: not a JSON object"),
        ('{"cause": ["x"], "category": "network"}', "invalid: unknown cause"),
        (
            '{"cause": "infrastructure", "category": "disk_full", "evidence": ""}',
            "invalid: category does not match cause",
        ),
        (
            '{"cause": "billing", "category": "network", "evidence": ""}',
            "invalid: category does not match cause",
        ),
        (
            '{"cause": "infrastructure", "category": "network", "evidence": 7}',
            "invalid: evidence is not text",
        ),
        (
            '{"cause": "infrastructure", "category": "network",'
            ' "evidence": "Run tests\\nError: ETIMEDOUT"}',
            "invalid: evidence is not a one-line summary",
        ),
        (
            '{"cause": "infrastructure", "category": "network", "evidence": "",'
            ' "checks": "tests"}',
            "invalid: checks is not a list",
        ),
    ],
)
def test_an_invalid_verdict_is_ignored_with_a_reason_and_removed(
    tmp_path, text, reason
):
    _write(tmp_path, text)
    assert ci_verdict.read(tmp_path) == (None, reason)
    assert not ci_verdict.path(tmp_path).exists()


def test_only_a_bounded_regular_file_is_read(tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text('{"cause": "billing", "category": "payment_failed"}')
    ci_verdict.path(tmp_path).parent.mkdir()
    ci_verdict.path(tmp_path).symlink_to(target)
    assert ci_verdict.read(tmp_path) == (None, "invalid: not a JSON object")
    assert not ci_verdict.path(tmp_path).is_symlink() and target.exists()
    _write(tmp_path, " " * (ci_verdict.MAX_BYTES + 1))
    assert ci_verdict.read(tmp_path) == (None, "invalid: not a JSON object")
    _write(tmp_path, "[" * 50_000)  # RecursionError, never an executor crash
    assert ci_verdict.read(tmp_path) == (None, "invalid: not a JSON object")
    assert not ci_verdict.path(tmp_path).exists()


def test_a_symlinked_scratch_directory_is_never_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ci_verdict.json").write_text(
        '{"cause": "billing", "category": "payment_failed", "evidence": ""}'
    )
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".autop").symlink_to(outside)
    assert ci_verdict.read(wt) == (None, "invalid: not a JSON object")
    ci_verdict.clear(wt)
    assert (outside / "ci_verdict.json").exists()


VALID = '{"cause": "billing", "category": "payment_failed", "evidence": ""}'


def _swap_after_check(monkeypatch, swap):
    """Replace the verdict in the window after it was found, as a lingering
    process could while the runner asks git whether the path is tracked."""

    swapped = []

    def tracked(wt):
        if not swapped:  # once: read() asks again when it clears
            swapped.append(swap(wt))
        return False

    monkeypatch.setattr(ci_verdict, "tracked", tracked)


def test_a_file_swapped_for_a_symlink_after_the_check_is_not_followed(
    tmp_path, monkeypatch
):
    outside = tmp_path / "outside.json"
    outside.write_text(VALID)
    wt = tmp_path / "wt"
    wt.mkdir()
    _write(wt, "{}")

    def swap(wt):
        ci_verdict.path(wt).unlink()
        ci_verdict.path(wt).symlink_to(outside)

    _swap_after_check(monkeypatch, swap)
    assert ci_verdict.read(wt) == (None, "invalid: not a JSON object")
    assert outside.read_text() == VALID


def test_a_scratch_directory_swapped_for_a_symlink_is_not_followed(
    tmp_path, monkeypatch
):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ci_verdict.json").write_text(VALID)
    wt = tmp_path / "wt"
    wt.mkdir()
    _write(wt, "{}")

    def swap(wt):
        ci_verdict.path(wt).unlink()
        ci_verdict.path(wt).parent.rmdir()
        ci_verdict.path(wt).parent.symlink_to(outside)

    _swap_after_check(monkeypatch, swap)
    assert ci_verdict.read(wt) == (None, "invalid: not a JSON object")
    assert (outside / "ci_verdict.json").read_text() == VALID


def test_clear_never_follows_a_scratch_directory_swapped_during_the_check(
    tmp_path, monkeypatch
):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ci_verdict.json").write_text(VALID)
    wt = tmp_path / "wt"
    wt.mkdir()
    _write(wt, "{}")

    def swap(wt):
        ci_verdict.path(wt).unlink()
        ci_verdict.path(wt).parent.rmdir()
        ci_verdict.path(wt).parent.symlink_to(outside)

    _swap_after_check(monkeypatch, swap)
    assert ci_verdict.clear(wt) is True  # nothing readable is left in the worktree
    assert (outside / "ci_verdict.json").read_text() == VALID


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_a_verdict_that_cannot_be_removed_is_reported_as_not_cleared(tmp_path):
    _write(tmp_path, VALID)
    scratch = ci_verdict.path(tmp_path).parent
    scratch.chmod(0o555)  # readable, not writable: the unlink fails
    try:
        assert ci_verdict.clear(tmp_path) is False
        assert ci_verdict.path(tmp_path).read_text() == VALID
    finally:
        scratch.chmod(0o755)


def test_a_file_swapped_for_a_fifo_never_blocks_the_read(tmp_path, monkeypatch):
    _write(tmp_path, "{}")

    def swap(wt):
        ci_verdict.path(wt).unlink()
        os.mkfifo(ci_verdict.path(wt))

    _swap_after_check(monkeypatch, swap)
    result = []
    reader = threading.Thread(target=lambda: result.append(ci_verdict.read(tmp_path)))
    reader.start()
    reader.join(timeout=5)
    if reader.is_alive():  # unblock the reader so the suite never hangs
        os.close(os.open(ci_verdict.path(tmp_path), os.O_WRONLY | os.O_NONBLOCK))
        reader.join()
    assert result == [(None, "invalid: not a JSON object")]


def test_a_file_that_grows_after_fstat_is_read_no_further_than_the_limit(
    tmp_path, monkeypatch
):
    # A valid verdict padded past the limit: accepted only if read in full.
    _write(tmp_path, VALID + " " * (2 * ci_verdict.MAX_BYTES))
    real_fstat, real_read, requested = os.fstat, os.read, []

    def fstat(fd):  # the size it had when checked, before it grew
        info = real_fstat(fd)
        return types.SimpleNamespace(st_mode=info.st_mode, st_size=len(VALID))

    def read(fd, n):
        requested.append(n)
        return real_read(fd, n)

    monkeypatch.setattr(ci_verdict.os, "fstat", fstat)
    monkeypatch.setattr(ci_verdict.os, "read", read)
    assert ci_verdict.read(tmp_path) == (None, "invalid: not a JSON object")
    assert sum(requested) <= ci_verdict.MAX_BYTES + 1
    assert not ci_verdict.path(tmp_path).exists()


def test_a_check_name_that_is_not_text_is_dropped_like_the_plane_does(tmp_path):
    _write(
        tmp_path,
        '{"cause": "infrastructure", "category": "network", "evidence": "dns",'
        ' "checks": ["tests", null, 7, "lint"]}',
    )
    verdict, ignored = ci_verdict.read(tmp_path)
    assert ignored == "" and verdict["checks"] == ["tests", "lint"]


def test_clear_removes_a_stale_verdict(tmp_path):
    _write(tmp_path, "{}")
    assert ci_verdict.clear(tmp_path) is True
    assert not ci_verdict.path(tmp_path).exists()
