"""Codex shell argv must retain per-command progress and stall evidence."""

import shlex

import pytest

from autop_runner.executor.external import external_event
from autop_runner.executor.telemetry import ListSink
from autop_runner.tools import tool_output
from tests.test_phase_watchdog import SECRET, _watchdog
from tests.test_phase_watchdog import killed as killed
from tests.test_phase_watchdog import timers as timers

ARGV = ["npm", "test", "--", "--reporter=line"]
SCRIPT = (
    "LD_LIBRARY_PATH=/tmp/autop-pw-root/usr/lib/aarch64-linux-gnu "
    "FONTCONFIG_PATH=/tmp/autop-pw-root/etc/fonts "
    'PATH="/tmp/autop-job-cmbr2ba8/bin:$AUTOP_TOOL_OUTPUT_DIR/bin:$PATH" '
    "autop-tool-output npm test -- --reporter=line"
)


@pytest.mark.parametrize("shell", ["/usr/bin/bash", "/bin/sh", "zsh", "dash"])
@pytest.mark.parametrize("flag", ["-c", "-lc", "-cl"])
@pytest.mark.parametrize(
    "wrapper",
    [
        "autop-tool-output",
        "$AUTOP_TOOL_OUTPUT_DIR/bin/autop-tool-output",
        '"${AUTOP_TOOL_OUTPUT_DIR}/bin/autop-tool-output"',
    ],
)
def test_codex_shell_output_prevents_false_stall_then_supplies_evidence(
    tmp_path, timers, killed, shell, flag, wrapper
):
    watchdog = _watchdog(progress_directory=tmp_path)
    command = shlex.join([shell, flag, SCRIPT.replace("autop-tool-output", wrapper)])
    external_event(
        "codex",
        {
            "type": "item.started",
            "item": {"type": "command_execution", "id": "tests", "command": command},
        },
        {},
        ListSink(),
        phase_watchdog=watchdog,
    )
    marker = tool_output.progress_path(tmp_path, ARGV)
    marker.write_text("123:40")
    tool_output.progress_output_path(marker, "123:40").write_text(
        f"[42/100] tests/chat.spec.ts\nwaiting {SECRET}\n"
    )
    timers[-1].callback()  # Codex has no intermediate tool output events.
    assert not watchdog.timed_out.is_set()
    assert killed == []
    assert len(timers) == 2
    timers[-1].callback()  # A genuinely silent next interval still stops it.
    assert watchdog.timed_out.is_set()
    assert watchdog.stalled_output == (
        "[42/100] tests/chat.spec.ts\nwaiting [REDACTED]"
    )


@pytest.mark.parametrize(
    "script",
    [
        "echo autop-tool-output npm test -- --reporter=line",
        "autop-tool-output npm test -- --reporter=line && echo done",
        'autop-tool-output npm test "$ARGS"',
        "autop-tool-output npm test `echo args`",
        "autop-tool-output npm 'unterminated",
        "$OTHER_DIR/bin/autop-tool-output npm test -- --reporter=line",
        "${AUTOP_TOOL_OUTPUT_DIR:-/tmp}/bin/autop-tool-output npm test -- --reporter=line",
        "$AUTOP_TOOL_OUTPUT_DIR/bin/autop-tool-output npm test $ARGS",
        "AUTOP_TOOL_OUTPUT_DIR=/other autop-tool-output npm test -- --reporter=line",
        "AUTOP_TOOL_OUTPUT_DIR=/other "
        "$AUTOP_TOOL_OUTPUT_DIR/bin/autop-tool-output npm test -- --reporter=line",
    ],
)
def test_unproven_shell_argv_cannot_borrow_progress(tmp_path, timers, killed, script):
    watchdog = _watchdog(progress_directory=tmp_path)
    watchdog.start("tests", shlex.join(["/bin/bash", "-lc", script]))
    tool_output.progress_path(tmp_path, ARGV).write_text("123:40")
    timers[-1].callback()
    assert watchdog.timed_out.is_set()
    assert watchdog.stalled_output == ""


def test_nested_shell_and_direct_command_share_ambiguity(tmp_path, timers, killed):
    watchdog = _watchdog(progress_directory=tmp_path)
    nested = shlex.join(["/bin/bash", "-lc", SCRIPT])
    watchdog.start("nested", shlex.join(["/bin/sh", "-c", nested]))
    watchdog.start(
        "direct", "$AUTOP_TOOL_OUTPUT_DIR/bin/autop-tool-output " + shlex.join(ARGV)
    )
    tool_output.progress_path(tmp_path, ARGV).write_text("123:40")
    watchdog.finish(("direct",))
    timers[0].callback()
    assert watchdog.timed_out.is_set()
    assert watchdog.stalled_output == ""


def test_shell_leftover_progress_is_not_a_new_runs_output(tmp_path, timers, killed):
    marker = tool_output.progress_path(tmp_path, ARGV)
    marker.write_text("123:40")
    tool_output.progress_output_path(marker, "123:40").write_text("old test output")
    watchdog = _watchdog(progress_directory=tmp_path)
    watchdog.start(
        "tests",
        shlex.join(
            [
                "/bin/bash",
                "-lc",
                SCRIPT.replace(
                    "autop-tool-output", "$AUTOP_TOOL_OUTPUT_DIR/bin/autop-tool-output"
                ),
            ]
        ),
    )
    timers[-1].callback()
    assert watchdog.timed_out.is_set()
    assert watchdog.stalled_output == ""


# ── sequential set-up before the wrapper (R028) ─────────────────────────────

# The shape that stalled example-mail/mail-web#1362 (job d491c2a0): a
# `source` line, then the wrapped aggregate gate on its own line.
INCIDENT = (
    "source /tmp/example-mail-review-pg/test.env\n"
    "PATH=/tmp/example-mail-review-tools/node_modules/.bin:$PATH "
    "NODE_OPTIONS=--max-old-space-size=6144 VITEST_MAX_FORKS=2 "
    "VITEST_MIN_FORKS=1 CI=true autop-tool-output npm test -- --reporter=line"
)


@pytest.mark.parametrize(
    "script",
    [
        INCIDENT,
        INCIDENT + "\n",
        "cd functions; autop-tool-output npm test -- --reporter=line",
        "cd functions && autop-tool-output npm test -- --reporter=line",
        "cd functions;\nexport PATH=$HOME/bin:$PATH\n" + SCRIPT,
        'cd "dir with ; and \n inside" && ' + SCRIPT,
    ],
)
def test_sequential_setup_before_the_wrapper_keeps_its_progress(
    tmp_path, timers, killed, script
):
    watchdog = _watchdog(progress_directory=tmp_path)
    watchdog.start("tests", shlex.join(["/usr/bin/bash", "-c", script]))
    tool_output.progress_path(tmp_path, ARGV).write_text("123:40")
    timers[-1].callback()
    assert not watchdog.timed_out.is_set()
    assert len(timers) == 2
    timers[-1].callback()  # no further progress: the next interval still stops it
    assert watchdog.timed_out.is_set()


@pytest.mark.parametrize(
    "script",
    [
        "sleep 600 & autop-tool-output npm test -- --reporter=line",
        "sleep 600 &\nautop-tool-output npm test -- --reporter=line",
        "make deps | tee log; autop-tool-output npm test -- --reporter=line",
        "make deps > log; autop-tool-output npm test -- --reporter=line",
        "false || autop-tool-output npm test -- --reporter=line",
        "(cd functions); autop-tool-output npm test -- --reporter=line",
        "cd $(pwd); autop-tool-output npm test -- --reporter=line",
        "cd `pwd`; autop-tool-output npm test -- --reporter=line",
        "export AUTOP_TOOL_OUTPUT_DIR=/other; "
        "autop-tool-output npm test -- --reporter=line",
        "autop-tool-output npm test -- --reporter=line\necho done",
        "autop-tool-output npm test -- --reporter=line; sleep 600",
        "echo 'autop-tool-output npm test -- --reporter=line'",
    ],
)
def test_unsafe_setup_or_trailing_work_cannot_borrow_progress(
    tmp_path, timers, killed, script
):
    watchdog = _watchdog(progress_directory=tmp_path)
    watchdog.start("tests", shlex.join(["/usr/bin/bash", "-c", script]))
    tool_output.progress_path(tmp_path, ARGV).write_text("123:40")
    timers[-1].callback()
    assert watchdog.timed_out.is_set()


def _codex_command(state, watchdog, etype, tool_id, command, output=None):
    item = {"type": "command_execution", "id": tool_id, "command": command}
    if output is not None:
        item["aggregated_output"] = output
    external_event(
        "codex",
        {"type": etype, "item": item},
        state,
        ListSink(),
        phase_watchdog=watchdog,
    )


def test_a_yielded_codex_gate_with_progress_outlives_its_siblings(
    tmp_path, timers, killed
):
    """Codex yields a long exec and keeps working: short sibling commands start
    and finish while the wrapped gate stays silent on the stream. Its marker,
    not the stream, is what proves it alive (job d491c2a0)."""
    watchdog = _watchdog(progress_directory=tmp_path)
    state = {"last_gate": ""}
    gate = shlex.join(["/usr/bin/bash", "-c", INCIDENT])
    _codex_command(state, watchdog, "item.started", "item_73", gate)
    for sibling in ("item_74", "item_76"):
        diff = "/usr/bin/bash -c 'autop-tool-output git diff --check'"
        _codex_command(state, watchdog, "item.started", sibling, diff)
        _codex_command(state, watchdog, "item.completed", sibling, diff, "")
    marker = tool_output.progress_path(tmp_path, ARGV)
    gate_timer = next(t for t in timers if not t.cancelled)
    marker.write_text("123:4096")
    gate_timer.callback()
    assert not watchdog.timed_out.is_set()
    marker.write_text("123:8192")
    timers[-1].callback()
    assert not watchdog.timed_out.is_set()
    _codex_command(state, watchdog, "item.completed", "item_73", gate, "ok")
    assert killed == []
