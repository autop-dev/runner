from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

from autop_runner.credentials.refusal_log import append_refusal, gate_context
from autop_runner.executor.external import guard_script
from autop_runner.executor.outcome import RunOutcome, read_autop_blockers
from autop_runner.tools import tool_output


def _run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, env=env, capture_output=True, text=True, check=False)


def _wait_for(path: pathlib.Path) -> None:
    deadline = time.monotonic() + 5
    while not path.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {path}")
        time.sleep(0.01)


def test_gate_wrapper_exports_a_bounded_redacted_command(tmp_path):
    secret = "ghp_" + "a" * 30
    env = {
        **os.environ,
        "AUTOP_TOOL_OUTPUT_DIR": str(tmp_path),
        "AUTOP_TOOL_OUTPUT_MAX_BYTES": "16384",
    }
    pytest = tmp_path / "pytest"
    pytest.write_text(
        f"#!{sys.executable}\nimport os\nprint(os.environ['AUTOP_GATE_COMMAND'])\n"
    )
    pytest.chmod(0o755)
    result = _run(
        [
            sys.executable,
            str(pathlib.Path(tool_output.__file__)),
            str(pytest),
            secret,
        ],
        env,
    )

    assert result.returncode == 0
    assert secret not in result.stdout
    assert "[redacted]" in result.stdout
    assert len(result.stdout.strip()) <= 200


def test_gate_context_survives_child_autop_environment_scrub(tmp_path):
    log = tmp_path / "guard-refusals.jsonl"
    real = tmp_path / "real-git"
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    git = tmp_path / "git"
    git.write_text(guard_script(str(real), "git", guard_log=str(log)))
    git.chmod(0o755)
    pytest = tmp_path / "pytest"
    pytest.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess\n"
        "env = {k: v for k, v in os.environ.items() if not k.startswith('AUTOP_')}\n"
        f"raise SystemExit(subprocess.run({[str(git), 'push', '--force']!r}, env=env).returncode)\n"
    )
    pytest.chmod(0o755)
    env = {
        **os.environ,
        "AUTOP_GUARD_LOG": str(log),
        "AUTOP_TOOL_OUTPUT_DIR": str(tmp_path / "output"),
        "AUTOP_TOOL_OUTPUT_MAX_BYTES": "16384",
    }

    result = _run(
        [sys.executable, str(pathlib.Path(tool_output.__file__)), str(pytest)], env
    )

    assert result.returncode == 126
    blockers, total = read_autop_blockers(log)
    assert total == 1
    assert blockers[0]["guard"] == "codex-git"
    assert blockers[0]["gate"] == str(pytest)
    assert not pathlib.Path(str(log) + ".gate").exists()

    outside = _run([str(git), "push", "--force"], os.environ.copy())
    assert outside.returncode == 126
    assert read_autop_blockers(log) == (blockers, total)


def test_overlapping_gate_contexts_do_not_restore_a_completed_gate(
    tmp_path, monkeypatch
):
    log = tmp_path / "guard-refusals.jsonl"
    monkeypatch.setenv("AUTOP_GUARD_LOG", str(log))
    monkeypatch.delenv("AUTOP_GATE_COMMAND", raising=False)
    first = gate_context(str(log), "pytest first")
    second = gate_context(str(log), "pytest second")

    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)
    append_refusal("credential-git", "git push", "blocked during second")
    second.__exit__(None, None, None)
    append_refusal("credential-git", "git push", "blocked after both")

    blockers, total = read_autop_blockers(log)
    assert total == 1
    assert blockers[0]["gate"] == "pytest second"
    assert not pathlib.Path(str(log) + ".gate").exists()


def test_overlapping_gates_attribute_only_their_own_descendants(tmp_path):
    log = tmp_path / "guard-refusals.jsonl"
    real = tmp_path / "real-git"
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    git = tmp_path / "git"
    git.write_text(guard_script(str(real), "git", guard_log=str(log)))
    git.chmod(0o755)
    first_ready = tmp_path / "first-ready"
    second_ready = tmp_path / "second-ready"
    release_second = tmp_path / "release-second"
    first_gate = tmp_path / "first" / "pytest"
    first_gate.parent.mkdir()
    first_gate.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, subprocess, time\n"
        f"pathlib.Path({str(first_ready)!r}).touch()\n"
        "deadline = time.monotonic() + 5\n"
        f"while not pathlib.Path({str(second_ready)!r}).exists():\n"
        "    if time.monotonic() >= deadline:\n"
        "        raise SystemExit(2)\n"
        "    time.sleep(0.01)\n"
        "env = {k: v for k, v in os.environ.items() "
        "if not k.startswith('AUTOP_')}\n"
        f"raise SystemExit(subprocess.run({[str(git), 'push', '--force']!r}, "
        "env=env).returncode)\n"
    )
    first_gate.chmod(0o755)
    second_gate = tmp_path / "second" / "pytest"
    second_gate.parent.mkdir()
    second_gate.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, time\n"
        f"pathlib.Path({str(second_ready)!r}).touch()\n"
        "deadline = time.monotonic() + 5\n"
        f"while not pathlib.Path({str(release_second)!r}).exists():\n"
        "    if time.monotonic() >= deadline:\n"
        "        raise SystemExit(2)\n"
        "    time.sleep(0.01)\n"
    )
    second_gate.chmod(0o755)
    env = {
        **os.environ,
        "AUTOP_GUARD_LOG": str(log),
        "AUTOP_TOOL_OUTPUT_DIR": str(tmp_path / "output"),
        "AUTOP_TOOL_OUTPUT_MAX_BYTES": "16384",
    }
    wrapper = [sys.executable, str(pathlib.Path(tool_output.__file__))]
    first = subprocess.Popen(
        [*wrapper, str(first_gate)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    second = None
    try:
        _wait_for(first_ready)
        second = subprocess.Popen(
            [*wrapper, str(second_gate)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        _wait_for(second_ready)
        first.communicate(timeout=5)
        assert first.returncode == 126

        outside = _run([str(git), "push", "--force"], os.environ.copy())
        assert outside.returncode == 126
        blockers, total = read_autop_blockers(log)
        assert total == 1
        assert blockers[0]["gate"] == str(first_gate)
    finally:
        release_second.touch()
        if first.poll() is None:
            first.kill()
        first.communicate()
        if second is not None:
            try:
                second.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                second.kill()
                second.communicate()


def test_killed_gate_wrapper_does_not_own_later_refusals(tmp_path):
    log = tmp_path / "guard-refusals.jsonl"
    real = tmp_path / "real-git"
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    git = tmp_path / "git"
    git.write_text(guard_script(str(real), "git", guard_log=str(log)))
    git.chmod(0o755)
    child_pid = tmp_path / "child-pid"
    pytest = tmp_path / "pytest"
    pytest.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, time\n"
        f"pathlib.Path({str(child_pid)!r}).write_text(str(os.getpid()))\n"
        "while True:\n"
        "    time.sleep(1)\n"
    )
    pytest.chmod(0o755)
    env = {
        **os.environ,
        "AUTOP_GUARD_LOG": str(log),
        "AUTOP_TOOL_OUTPUT_DIR": str(tmp_path / "output"),
        "AUTOP_TOOL_OUTPUT_MAX_BYTES": "16384",
    }
    wrapper = subprocess.Popen(
        [sys.executable, str(pathlib.Path(tool_output.__file__)), str(pytest)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_for(child_pid)
        wrapper.kill()
        wrapper.communicate(timeout=5)
        assert pathlib.Path(str(log) + ".gate").exists()

        outside = _run([str(git), "push", "--force"], os.environ.copy())
        assert outside.returncode == 126
        assert read_autop_blockers(log) == ((), 0)
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
            wrapper.communicate()
        if child_pid.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(child_pid.read_text()), 15)


def test_wrapped_non_gate_refusal_is_not_reported(tmp_path):
    log = tmp_path / "refusals.jsonl"
    real = tmp_path / "real-git"
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    git = tmp_path / "git"
    git.write_text(guard_script(str(real), "git", guard_log=str(log)))
    git.chmod(0o755)
    env = {
        **os.environ,
        "AUTOP_TOOL_OUTPUT_DIR": str(tmp_path / "output"),
        "AUTOP_TOOL_OUTPUT_MAX_BYTES": "16384",
    }

    result = _run(
        [
            sys.executable,
            str(pathlib.Path(tool_output.__file__)),
            str(git),
            "push",
            "--force",
        ],
        env,
    )

    assert result.returncode == 126
    assert read_autop_blockers(log) == ((), 0)


def test_nested_non_gate_wrapper_preserves_enclosing_gate_marker(tmp_path):
    log = tmp_path / "refusals.jsonl"
    real = tmp_path / "real-git"
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    git = tmp_path / "git"
    git.write_text(guard_script(str(real), "git", guard_log=str(log)))
    git.chmod(0o755)
    pytest = tmp_path / "pytest"
    nested_command = [
        sys.executable,
        str(pathlib.Path(tool_output.__file__)),
        str(git),
        "push",
        "--force",
    ]
    pytest.write_text(
        f"#!{sys.executable}\n"
        "import subprocess\n"
        f"raise SystemExit(subprocess.run({nested_command!r}, check=False).returncode)\n"
    )
    pytest.chmod(0o755)
    env = {
        **os.environ,
        "AUTOP_TOOL_OUTPUT_DIR": str(tmp_path / "output"),
        "AUTOP_TOOL_OUTPUT_MAX_BYTES": "16384",
    }

    result = _run(
        [sys.executable, str(pathlib.Path(tool_output.__file__)), str(pytest)], env
    )

    assert result.returncode == 126
    blockers, total = read_autop_blockers(log)
    assert total == 1
    assert blockers[0]["guard"] == "codex-git"
    assert blockers[0]["gate"] == str(pytest)


def test_each_guard_refusal_under_a_gate_is_deduped_with_a_count(tmp_path):
    log = tmp_path / "refusals.jsonl"
    env = {**os.environ, "AUTOP_GATE_COMMAND": ".venv/bin/pytest -v"}
    real = tmp_path / "real"
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    guarded = []
    for name, args in (("git", ["push", "--force"]), ("gh", ["pr", "merge", "1"])):
        wrapper = tmp_path / f"guard-{name}"
        wrapper.write_text(guard_script(str(real), name, guard_log=str(log)))
        wrapper.chmod(0o755)
        guarded.append(([str(wrapper), *args], 126))
    real_git = shutil.which("git", path=os.defpath) or "git"
    credential_env = {**env, "AUTOP_GUARD_LOG": str(log)}
    credential_env.pop("AUTOP_TOKEN_SOCKET", None)
    credential_env.pop("AUTOP_REAL_GH", None)
    credential_env["AUTOP_PUSH_REFS"] = "refs/heads/allowed"
    guarded.extend(
        [
            (
                [
                    sys.executable,
                    "-m",
                    "autop_runner.credentials.git_wrapper",
                    real_git,
                    "push",
                    "origin",
                    "main",
                ],
                1,
            ),
            (
                [
                    sys.executable,
                    "-m",
                    "autop_runner.credentials.gh_wrapper",
                    "pr",
                    "list",
                ],
                4,
            ),
        ]
    )

    for argv, expected in guarded:
        run_env = credential_env if "credentials." in " ".join(argv) else env
        for _ in range(2):
            result = _run(argv, run_env)
            assert result.returncode == expected

    blockers, total = read_autop_blockers(log)
    assert total == 4
    assert {item["guard"] for item in blockers} == {
        "codex-git",
        "codex-gh",
        "credential-git",
        "credential-gh",
    }
    assert all(item["count"] == 2 for item in blockers)
    assert all(item["gate"] == ".venv/bin/pytest -v" for item in blockers)


def test_refusal_outside_a_gate_is_not_reported(tmp_path, monkeypatch):
    log = tmp_path / "refusals.jsonl"
    monkeypatch.setenv("AUTOP_GUARD_LOG", str(log))
    monkeypatch.delenv("AUTOP_GATE_COMMAND", raising=False)
    append_refusal("credential-gh", "gh pr create", "autop: refused")

    assert read_autop_blockers(log) == ((), 0)


def test_blockers_are_redacted_bounded_and_capped(tmp_path, monkeypatch):
    log = tmp_path / "refusals.jsonl"
    monkeypatch.setenv("AUTOP_GUARD_LOG", str(log))
    monkeypatch.setenv("AUTOP_GATE_COMMAND", "pytest " + "x" * 300)
    secret = "ghp_" + "z" * 30
    for index in range(12):
        append_refusal(
            "credential-git",
            f"git push {index}",
            f"autop: {secret} " + "m" * 400,
        )

    blockers, total = read_autop_blockers(log)
    assert len(blockers) == 10 and total == 12
    assert all(len(item["message"]) <= 300 for item in blockers)
    assert all(len(item["gate"]) <= 200 for item in blockers)
    assert secret not in json.dumps(blockers)


def test_missing_or_garbled_log_is_empty(tmp_path):
    missing = tmp_path / "missing.jsonl"
    assert read_autop_blockers(missing) == ((), 0)
    missing.write_text("not json\n{broken\n")
    assert read_autop_blockers(missing) == ((), 0)


def test_json_parser_limit_failures_are_empty(tmp_path):
    malformed = {
        "deeply-nested": "[" * 10_000 + "0" + "]" * 10_000,
        "oversized-integer": "9" * 10_000,
    }
    for name, payload in malformed.items():
        log = tmp_path / f"{name}.jsonl"
        log.write_text(payload + "\n")
        assert read_autop_blockers(log) == ((), 0)


def test_unicode_read_failure_after_valid_record_discards_blockers(tmp_path):
    log = tmp_path / "refusals.jsonl"
    record = {
        "guard": "codex-git",
        "operation": "git push main",
        "message": "autop: push to main denied",
        "gate": "pytest -v",
    }
    log.write_bytes((json.dumps(record) + "\n").encode() + b"\xff\n")

    assert read_autop_blockers(log) == ((), 0)


def test_malformed_guard_types_are_ignored(tmp_path):
    log = tmp_path / "refusals.jsonl"
    records = [
        {
            "guard": guard,
            "operation": "git push",
            "message": "autop: refused",
            "gate": "pytest -v",
        }
        for guard in ([], {})
    ]
    log.write_text("".join(json.dumps(record) + "\n" for record in records))

    assert read_autop_blockers(log) == ((), 0)


def test_refusals_after_256_kib_are_counted(tmp_path):
    log = tmp_path / "refusals.jsonl"
    first = {
        "guard": "codex-git",
        "operation": "git push main",
        "message": "autop: push to main denied",
        "gate": "pytest -v",
    }
    outside_gate = {**first, "gate": ""}
    late = {
        "guard": "credential-gh",
        "operation": "gh pr merge",
        "message": "autop: restricted gh operation denied",
        "gate": "pytest -v",
    }
    filler = (json.dumps(outside_gate) + "\n") * 3_000
    log.write_text(
        json.dumps(first)
        + "\n"
        + filler
        + json.dumps(first)
        + "\n"
        + json.dumps(late)
        + "\n"
    )
    assert log.stat().st_size > 256 * 1024

    blockers, total = read_autop_blockers(log)

    assert total == 2
    assert blockers[0]["count"] == 2
    assert blockers[1]["guard"] == "credential-gh"


def test_refusal_logging_never_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOP_GUARD_LOG", str(tmp_path))
    append_refusal("credential-git", "git push", "autop: refused")


def test_protocol_32_omits_blocker_fields():
    blocker = {
        "guard": "codex-git",
        "operation": "git push main",
        "message": "autop: push to main denied",
        "count": 1,
        "gate": "pytest -v",
    }
    outcome = RunOutcome(
        False, "failed", autop_blockers=(blocker,), autop_blockers_total=1
    )

    assert "autop_blockers" not in outcome.to_wire(protocol=32)
    assert outcome.to_wire(protocol=34)["autop_blockers"] == [blocker]
    assert outcome.to_wire(protocol=34)["autop_blockers_total"] == 1
