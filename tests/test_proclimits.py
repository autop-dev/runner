import resource
import subprocess
import sys

from autop_runner import proclimits


def test_jobs_inherit_a_zero_core_limit():
    """web#85: a crashed child's `core` file in the worktree blocked
    publication; children of the runner must not dump core."""
    soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
    try:
        proclimits.disable_core_dumps()
        assert resource.getrlimit(resource.RLIMIT_CORE) == (0, hard)
        child = subprocess.run(
            [
                sys.executable,
                "-c",
                "import resource; print(resource.getrlimit(resource.RLIMIT_CORE)[0])",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert child.stdout.strip() == "0"
    finally:
        resource.setrlimit(resource.RLIMIT_CORE, (soft, hard))


def test_a_refused_limit_is_logged_not_raised(monkeypatch, caplog):
    def refuse(*_a):
        raise ValueError("not allowed")

    monkeypatch.setattr(proclimits.resource, "setrlimit", refuse)
    proclimits.disable_core_dumps()
    assert "could not disable core dumps" in caplog.text
