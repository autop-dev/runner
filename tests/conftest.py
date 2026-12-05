"""Hermetic env: no runner credential, control URL, or provider key from the
developer's shell may reach the suite. The runner never *reads* provider keys,
but it must not accidentally inherit them into a child either, so the scrub
covers both namespaces.

The whole `AUTOP_*` namespace goes, not only the credential: the runner
verifies this repository from inside its own agent session, which exports
the live guard scope, guard state directory, run deadline and token socket.
Inherited, they route the hook tests' denials into the session's real
`~/.autop/guards` counter, exhaust its budget, and flip later denials to
allows. Its shim directories and git exec path go with those variables: the
job's `git` shim re-exports the socket and refuses the fixtures' local pushes.
The outer Claude Code session's own `CLAUDE_CODE_*` settings and messaging
token go for the same reason. The same session exports `GIT_CONFIG_*`
overrides naming the job's credential helper, so the suite starts from
`gitenv.scrub` (and the job env's own `STRIPPED` credential keys): real-git
tests act on their own temporary repositories with no inherited location or
config-override environment variable and never prompt."""

from __future__ import annotations

import io as _io
import json as _json
import os
import pathlib
import sys
import tempfile as _tempfile
from collections.abc import Mapping

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from autop_runner import gitenv
from autop_runner.credentials.env import STRIPPED as _JOB_STRIPPED


@pytest.fixture
def fixture_file_transport(monkeypatch):
    """Allow disposable offline remotes for tests of unrelated Git behavior.

    Transport refusal regressions must not request this fixture. Production
    has no local-transport opt-in.
    """
    original = gitenv.runner_git_env

    def offline_env(*args, **kwargs):
        env = original(*args, **kwargs)
        # Git's explicit protocol whitelist takes precedence over config and
        # survives the fixture's credential-shim subprocesses. Keep network
        # transports disabled while allowing these disposable local remotes.
        env["GIT_ALLOW_PROTOCOL"] = "file"
        return env

    monkeypatch.setattr(gitenv, "runner_git_env", offline_env)


_PREFIXES = ("ATC_", "AUTOPILOT_", "AUTOP_", "CLAUDE_CODE_")
_KEYS = {
    "CLAUDECODE",
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "MOONSHOT_API_KEY",
} | _JOB_STRIPPED
_EXTERNAL_GUARD_MARKER = b"autop_runner.credentials.refusal_log"


def _external_guard_dir(path: str) -> bool:
    """Recognize the generated Codex/Gemini guard without trusting its env."""
    for name in ("git", "gh"):
        try:
            with open(os.path.join(path, name), "rb") as stream:
                if _EXTERNAL_GUARD_MARKER in stream.read(16_384):
                    return True
        except OSError:
            continue
    return False


def undone(env: Mapping[str, str]) -> dict[str, str]:
    """Return ``env`` without the current job's git and runtime guards."""
    clean = dict(env)
    socket = clean.get("AUTOP_TOKEN_SOCKET")
    if not socket:
        return clean

    job_dir = os.path.dirname(socket)
    real_job_dir = os.path.realpath(job_dir)

    def under_job_dir(path: str) -> bool:
        real_path = os.path.realpath(path)
        return (
            path == job_dir
            or path.startswith(job_dir + os.sep)
            or (
                real_path == real_job_dir or real_path.startswith(real_job_dir + os.sep)
            )
        )

    external_roots: set[str] = set()
    if "PATH" in clean:
        paths = clean["PATH"].split(os.pathsep)
        external_guard_dirs = {path for path in paths if _external_guard_dir(path)}
        external_roots = {
            os.path.realpath(os.path.dirname(path)) for path in external_guard_dirs
        }
        clean["PATH"] = os.pathsep.join(
            path
            for path in paths
            if not under_job_dir(path) and path not in external_guard_dirs
        )
    if "GIT_EXEC_PATH" in clean and under_job_dir(clean["GIT_EXEC_PATH"]):
        del clean["GIT_EXEC_PATH"]
    for key in ("TMPDIR", "TMP", "TEMP"):
        if key not in clean:
            continue
        value = os.path.realpath(clean[key])
        if any(
            value == root or value.startswith(root + os.sep) for root in external_roots
        ):
            del clean[key]
    return clean


_hermetic = {
    k: v
    for k, v in gitenv.scrub(undone(os.environ)).items()
    if not k.startswith(_PREFIXES) and k not in _KEYS
}
os.environ.clear()
os.environ.update(_hermetic)
# Pytest can resolve TMPDIR before importing this conftest. Re-resolve it from
# the cleaned environment so executor scratch tests do not inherit that cache.
_tempfile.tempdir = None


@pytest.fixture
def valid_config(tmp_path: pathlib.Path) -> dict:
    ws = tmp_path / "ws" / "example"
    ws.mkdir(parents=True)
    # Discoverable metadata; repository commands are stubbed by callers.
    git_metadata(ws / ".git")
    return {
        "schema_version": 1,
        "name": "macmini-1",
        "labels": ["local-ssd"],
        "max_concurrent_jobs": 2,
        "repos": {"autop-dev/example": {"workspace": str(ws)}},
        "runtimes": ["claude", "codex"],
    }


# ── agent-run fixtures (ported from the Autopilot core's tests/conftest.py) ──


class RecordingStdin:
    """A text-mode child stdin that preserves the exact bytes it received."""

    def __init__(self):
        self.payload = b""
        self.closed = False

    @property
    def buffer(self):
        return self

    def write(self, value):
        self.payload += value.encode("utf-8") if isinstance(value, str) else value
        return len(value)

    def close(self):
        self.closed = True


class FakePopen:
    """Stand-in for the streaming child in run_agent: line-iterable stdout,
    readable stderr, wait()/kill()."""

    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = _io.StringIO(stdout)
        self.stderr = _io.StringIO(stderr)
        self.stdin = RecordingStdin()
        self.returncode = returncode
        self.pid = 4242

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


RESULT_EVENT = (
    _json.dumps({"type": "result", "subtype": "success", "result": "ok"}) + "\n"
)


@pytest.fixture
def synthetic_checkout(tmp_path):
    """A supported checkout marker for runtime tests with fake agent processes."""
    git_metadata(tmp_path / ".git")
    return tmp_path


def git_metadata(path):
    """Minimal discoverable metadata for tests that stub repository commands."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "objects").mkdir(exist_ok=True)
    (path / "refs").mkdir(exist_ok=True)
    (path / "HEAD").write_text("ref: refs/heads/main\n")


@pytest.fixture
def settings(tmp_path):
    from autop_runner.executor.settings import RuntimeSettings

    return RuntimeSettings(state_dir=tmp_path / "state")


@pytest.fixture(autouse=True)
def _fast_remote_proof(monkeypatch):
    """The runner now proves every changed run with bounded, backed-off remote
    reads (core b4c1b5d conftest). Tests on synthetic, non-git worktrees must
    not spend the production backoff; a non-zero base keeps dedicated backoff
    assertions meaningful."""
    from autop_runner.executor import remote_proof

    monkeypatch.setattr(remote_proof, "LOOKUP_RETRY_SECONDS", 0.001)


@pytest.fixture(autouse=True)
def _isolate_claude_trust_file(tmp_path, monkeypatch):
    """Never touch the developer's real ~/.claude.json."""
    from autop_runner.executor import runtime_prep

    monkeypatch.setattr(runtime_prep, "CLAUDE_JSON", tmp_path / "claude.json")


@pytest.fixture
def claude_popen(monkeypatch):
    """Patch runtime.subprocess.Popen; call with the fake child's output;
    returns a dict capturing the spawned cmd and kwargs."""
    from autop_runner.executor import runtime

    def install(stdout=RESULT_EVENT, stderr="", returncode=0):
        seen = {}

        def fake_popen(cmd, **kwargs):
            seen["cmd"] = cmd
            seen.update(kwargs)
            proc = FakePopen(stdout, stderr, returncode)
            close = proc.stdin.close

            def record_close():
                close()
                seen["stdin_payload"] = proc.stdin.payload
                seen["stdin_closed"] = proc.stdin.closed

            proc.stdin.close = record_close
            return proc

        monkeypatch.setattr(runtime.subprocess, "Popen", fake_popen)
        return seen

    return install


@pytest.fixture
def registered_session_popen(monkeypatch):
    """Fake an agent child while observing its inherited startup gate."""
    from autop_runner.executor import runtime

    def install(module, stdout=RESULT_EVENT, stderr="", returncode=0):
        seen = {}

        class Broker:
            def register_session(self, pid):
                assert pid == 4242
                os.set_blocking(seen["gate_reader"], False)
                with pytest.raises(BlockingIOError):
                    os.read(seen["gate_reader"], 1)
                seen["registered_before_release"] = True

            def forget_session(self, pid):
                assert pid == 4242
                seen["released"] = os.read(seen["gate_reader"], 1) == b"1"
                os.close(seen["gate_reader"])
                seen["forgotten"] = True

        broker = Broker()

        def fake_popen(cmd, **kwargs):
            seen["cmd"] = cmd
            seen.update(kwargs)
            seen["gate_reader"] = os.dup(kwargs["pass_fds"][0])
            proc = FakePopen(stdout, stderr, returncode)
            close = proc.stdin.close

            def record_close():
                close()
                seen["stdin_payload"] = proc.stdin.payload
                seen["stdin_closed"] = proc.stdin.closed

            proc.stdin.close = record_close
            return proc

        monkeypatch.setattr(module, "for_env", lambda _env: broker)
        monkeypatch.setattr(runtime.subprocess, "Popen", fake_popen)
        return seen

    return install
