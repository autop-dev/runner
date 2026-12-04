"""The Claude Code hooks (publish guard, pre-PR self-review guard), executed.

Ported verbatim from example-org/autopilot-core@48839d0 tests/test_dispatcher.py (the
`_init_repo` … `test_publish_guard_settings_*` block): the hooks are copied
unchanged except for the D19 rename (`AUTOPILOT_*` → `AUTOP_*`, `autopilot-`
→ `autop-`), so these tests are the evidence that the rename changed nothing.
"""

import concurrent.futures
import fcntl
import json
import os
import subprocess
import time

import pytest

from autop_runner.executor import runtime_prep


def _init_repo(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(path), "config", k, v], check=True)
    (path / "a.txt").write_text("base")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "base"], check=True)


def _run_guard(path, session):
    # TMPDIR is where the guard keeps its per-session block counter, so point it
    # at the test's own directory: otherwise a counter survives between test
    # runs and the budget test passes alone but fails in a full suite.
    return subprocess.run(
        [str(runtime_prep.PUBLISH_GUARD)],
        input=json.dumps({"session_id": session}),
        capture_output=True,
        text=True,
        cwd=str(path),
        env={**os.environ, "TMPDIR": str(path.parent)},
    ).stdout


def test_publish_guard_blocks_and_snapshots_untracked_work(tmp_path):
    """The guard must snapshot BEFORE blocking. Told it may not stop, an agent's
    cheapest escape is to delete the work — observed end-to-end — so the content
    has to survive `rm` without the agent's cooperation."""
    repo = tmp_path / "wt"
    repo.mkdir()
    _init_repo(repo)
    (repo / "feature.txt").write_text("PRECIOUS")

    decision = json.loads(_run_guard(repo, "sess-snap"))

    assert decision["decision"] == "block"
    assert "NEVER satisfy this check by destroying work" in decision["reason"]

    (repo / "feature.txt").unlink()  # the agent deletes it to look clean
    assert (
        subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        == ""
    )
    recovered = subprocess.run(
        ["git", "-C", str(repo), "show", "refs/autop/wip/sess-snap:feature.txt"],
        capture_output=True,
        text=True,
    )
    assert recovered.returncode == 0
    assert recovered.stdout == "PRECIOUS"


def test_publish_guard_allows_clean_tree(tmp_path):
    """A published run must not be trapped."""
    repo = tmp_path / "wt"
    repo.mkdir()
    _init_repo(repo)

    assert json.loads(_run_guard(repo, "sess-clean")) == {}


def test_publish_guard_allows_outside_a_git_repo(tmp_path):
    """Fails open: a guard that hangs a job is worse than the bug it prevents."""
    assert json.loads(_run_guard(tmp_path, "sess-nogit")) == {}


def test_publish_guard_stops_blocking_after_its_budget(tmp_path):
    """Bounded, so a stuck agent still lets the job finish and reach the
    dispatcher's deterministic preservation."""
    repo = tmp_path / "wt"
    repo.mkdir()
    _init_repo(repo)
    (repo / "feature.txt").write_text("work")

    decisions = [json.loads(_run_guard(repo, "sess-budget")) for _ in range(5)]

    assert [d.get("decision") for d in decisions[:3]] == ["block"] * 3
    assert decisions[3] == {} and decisions[4] == {}


def _review_event(
    name, command="", timestamp=None, review_level="high", result_status="completed"
):
    """One transcript event in the shape the PreToolUse guard consumes."""
    event = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "name": name,
                    "input": (
                        {"command": command}
                        if command
                        else (
                            {"level": review_level}
                            if name == "ReportFindings" and review_level is not None
                            else {}
                        )
                    ),
                }
            ]
        },
    }
    if timestamp:
        event["timestamp"] = timestamp
    if name != "ReportFindings":
        return json.dumps(event)
    event["message"]["content"][0]["id"] = "toolu-report-findings"
    result = {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu-report-findings",
                    "content": "findings recorded",
                }
            ]
        },
        "toolUseResult": {"status": result_status},
    }
    if timestamp:
        result["timestamp"] = timestamp
    return f"{json.dumps(event)}\n{json.dumps(result)}"


def _review_agent_event(
    agent_id, timestamp, result_timestamp=None, result_status="completed"
):
    """A parent-transcript launch/result pair for an isolated review agent."""
    tool_use_id = f"toolu-{agent_id}"
    launch = {
        "type": "assistant",
        "timestamp": timestamp,
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_use_id,
                    "name": "Agent",
                    "input": {"subagent_type": "code-reviewer"},
                }
            ]
        },
    }
    result = {
        "type": "user",
        "timestamp": result_timestamp or timestamp,
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": f"agentId: {agent_id}",
                }
            ]
        },
        "toolUseResult": {"status": result_status},
    }
    return json.dumps(launch), json.dumps(result)


def _bash_tool_event(tool_use_id, command, timestamp, result_timestamp):
    """A timestamped Bash launch/result pair from a Claude transcript."""
    launch = {
        "type": "assistant",
        "timestamp": timestamp,
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_use_id,
                    "name": "Bash",
                    "input": {"command": command},
                }
            ]
        },
    }
    result = {
        "type": "user",
        "timestamp": result_timestamp,
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": "done",
                }
            ]
        },
    }
    return json.dumps(launch), json.dumps(result)


def _run_pre_pr_review_guard(
    tmp_path,
    transcript,
    session="review-session",
    command="gh pr create --fill",
    subagent_transcripts=(),
    **env,
):
    transcript_path = tmp_path / f"{session}.jsonl"
    transcript_path.write_text(transcript)
    subagent_dir = tmp_path / session / "subagents"
    for index, subagent_transcript in enumerate(subagent_transcripts):
        agent_id = f"review-{index}"
        if isinstance(subagent_transcript, tuple):
            agent_id, subagent_transcript = subagent_transcript
        subagent_dir.mkdir(parents=True, exist_ok=True)
        (subagent_dir / f"agent-{agent_id}.jsonl").write_text(subagent_transcript)
    payload = {
        "session_id": session,
        "transcript_path": str(transcript_path),
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }
    child_env = {**os.environ, "TMPDIR": str(tmp_path), **env}
    return subprocess.run(
        [str(runtime_prep.PRE_PR_REVIEW_GUARD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=child_env,
    ).stdout


def test_pre_pr_review_guard_releases_inside_the_deadline_reserve(tmp_path):
    """The deadline escape hatch runs before it can touch the deny counter."""
    session = "deadline-reserve"
    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            "",
            session=session,
            AUTOP_RUN_DEADLINE=str(int(time.time()) + 10),
            AUTOP_PRE_PR_REVIEW_GUARD_RESERVE_SECONDS="20",
        )
    )

    assert decision == {}
    assert not (tmp_path / f"autop-pre-pr-review-{session.encode().hex()}").exists()


def test_pre_pr_review_guard_keeps_denial_outside_the_deadline_reserve(tmp_path):
    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            "",
            AUTOP_RUN_DEADLINE=str(int(time.time()) + 60),
            AUTOP_PRE_PR_REVIEW_GUARD_RESERVE_SECONDS="10",
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("elapsed", [0, 60, 7 * 24 * 60 * 60])
def test_pre_pr_review_guard_keeps_denial_for_an_expired_deadline(tmp_path, elapsed):
    """A deadline already in the past is stale, not a final-reserve release.

    It satisfies `remaining < reserve` with a negative remaining interval, so a
    one-sided comparison would disable the mandatory review for every later run
    that inherits the value.
    """
    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            "",
            AUTOP_RUN_DEADLINE=str(int(time.time()) - elapsed),
            AUTOP_PRE_PR_REVIEW_GUARD_RESERVE_SECONDS="600",
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    ("deadline", "reserve"),
    [
        (None, None),
        ("", "600"),
        ("not-an-epoch", "600"),
        # Parameter IDs must be identical when xdist workers collect in parallel.
        ("4102444800", "not-a-number"),
    ],
)
def test_pre_pr_review_guard_keeps_ordinary_denial_for_invalid_deadlines(
    tmp_path, deadline, reserve
):
    env = {}
    if deadline is not None:
        env["AUTOP_RUN_DEADLINE"] = deadline
    if reserve is not None:
        env["AUTOP_PRE_PR_REVIEW_GUARD_RESERVE_SECONDS"] = reserve

    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", **env))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_denies_compound_pr_creation_without_fresh_review(tmp_path):
    """PreToolUse must recognize a PR create after shell control operators."""
    decision = json.loads(
        _run_pre_pr_review_guard(tmp_path, "", command="cd repo && gh pr create --fill")
    )

    assert decision["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create; echo done",
        "gh pr create|tee out",
        "gh pr create>/tmp/out",
    ],
)
def test_pre_pr_review_guard_recognizes_pr_creation_before_shell_suffix(
    tmp_path, command
):
    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_recognizes_pr_new_alias(tmp_path):
    decision = json.loads(
        _run_pre_pr_review_guard(tmp_path, "", command="gh pr new --fill")
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "head_change",
    [
        "git commit -m later",
        "git cherry-pick deadbeef",
        "git merge topic",
        "git rebase main",
        "/usr/bin/git commit -m later",
    ],
)
def test_pre_pr_review_guard_denies_pending_head_change_before_pr_creation(
    tmp_path, head_change
):
    """A pending HEAD change cannot be covered by earlier review evidence."""
    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            _review_event("ReportFindings"),
            command=f"{head_change} && gh pr create --fill",
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_checks_every_pending_pr_creation(tmp_path):
    """A failed first attempt cannot authorize a PR after a later HEAD change."""
    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            _review_event("ReportFindings"),
            command="gh pr create || (git commit -m retry && gh pr create)",
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "2>/dev/null gh pr create --fill",
        "2>>errors.log gh pr create --fill",
        "3<&0 gh pr create --fill",
    ],
)
def test_pre_pr_review_guard_recognizes_pr_creation_after_numbered_redirection(
    tmp_path, command
):
    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "git log --grep commit",
        "git show --format commit HEAD",
        "git commit-graph write",
    ],
)
def test_pre_pr_review_guard_ignores_non_commit_git_commands(tmp_path, command):
    transcript = "\n".join(
        [_review_event("ReportFindings"), _review_event("Bash", command)]
    )

    assert json.loads(_run_pre_pr_review_guard(tmp_path, transcript)) == {}


def test_pre_pr_review_guard_recognizes_commit_with_git_global_option(tmp_path):
    transcript = "\n".join(
        [
            _review_event("ReportFindings"),
            _review_event("Bash", "git -C repo commit -m later"),
        ]
    )

    decision = json.loads(_run_pre_pr_review_guard(tmp_path, transcript))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "git cherry-pick deadbeef",
        "git merge topic",
        "git rebase main",
        "git reset --hard HEAD^",
        "git checkout topic",
        "git switch topic",
        "git revert HEAD",
        "git am change.patch",
        "git pull --ff-only",
        "/usr/bin/git commit -m later",
    ],
)
def test_pre_pr_review_guard_invalidates_review_after_head_change(tmp_path, command):
    transcript = "\n".join(
        [_review_event("ReportFindings"), _review_event("Bash", command)]
    )

    decision = json.loads(_run_pre_pr_review_guard(tmp_path, transcript))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_requires_review_after_latest_commit(tmp_path):
    stale = "\n".join(
        [_review_event("ReportFindings"), _review_event("Bash", "git commit -m later")]
    )
    fresh = stale + "\n" + _review_event("ReportFindings")

    assert (
        json.loads(_run_pre_pr_review_guard(tmp_path, stale, session="stale"))[
            "hookSpecificOutput"
        ]["permissionDecision"]
        == "deny"
    )
    assert json.loads(_run_pre_pr_review_guard(tmp_path, fresh, session="fresh")) == {}


def test_pre_pr_review_guard_reads_isolated_review_subagent_transcript(tmp_path):
    commit = _review_event(
        "Bash", "git commit -m implementation", "2026-08-07T10:00:00Z"
    )
    stale_review = _review_event("ReportFindings", timestamp="2026-08-07T09:59:00Z")
    fresh_review = _review_event("ReportFindings", timestamp="2026-08-07T10:01:00Z")
    stale_launch, stale_result = _review_agent_event(
        "stale", "2026-08-07T09:58:00Z", "2026-08-07T10:02:00Z"
    )
    fresh_launch, fresh_result = _review_agent_event(
        "fresh", "2026-08-07T10:00:30Z", "2026-08-07T10:02:00Z"
    )

    stale = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            f"{stale_launch}\n{commit}\n{stale_result}",
            session="subagent-stale",
            subagent_transcripts=[("stale", stale_review)],
        )
    )
    fresh = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            f"{commit}\n{fresh_launch}\n{fresh_result}",
            session="subagent-fresh",
            subagent_transcripts=[("fresh", fresh_review)],
        )
    )

    assert stale["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert fresh == {}


@pytest.mark.parametrize("failure", ["agent", "findings"])
def test_pre_pr_review_guard_requires_successful_review_completion(tmp_path, failure):
    agent_status = "failed" if failure == "agent" else "completed"
    findings_status = "failed" if failure == "findings" else "completed"
    launch, result = _review_agent_event(
        "review-failed",
        "2026-08-07T10:00:00Z",
        "2026-08-07T10:02:00Z",
        result_status=agent_status,
    )
    findings = _review_event(
        "ReportFindings",
        timestamp="2026-08-07T10:01:00Z",
        result_status=findings_status,
    )

    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            f"{launch}\n{result}",
            session=f"failed-{failure}",
            subagent_transcripts=[("review-failed", findings)],
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_rejects_review_started_before_newer_commit(tmp_path):
    """Review completion cannot freshen the HEAD snapshot captured at launch."""
    launch, result = _review_agent_event(
        "review-race", "2026-08-07T10:00:00Z", "2026-08-07T10:03:00Z"
    )
    commit = _review_event(
        "Bash", "git commit -m during-review", "2026-08-07T10:01:00Z"
    )
    findings = _review_event("ReportFindings", timestamp="2026-08-07T10:02:00Z")

    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            f"{launch}\n{commit}\n{result}",
            session="review-start-race",
            subagent_transcripts=[("review-race", findings)],
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"

    fresh_launch, fresh_result = _review_agent_event(
        "review-current", "2026-08-07T10:01:30Z", "2026-08-07T10:03:00Z"
    )
    fresh = _run_pre_pr_review_guard(
        tmp_path,
        f"{commit}\n{fresh_launch}\n{fresh_result}",
        session="review-start-current",
        subagent_transcripts=[("review-current", findings)],
    )

    assert json.loads(fresh) == {}


def test_pre_pr_review_guard_uses_head_change_tool_completion_time(tmp_path):
    """A delayed commit is newer than a review started while its Bash ran."""
    bash_start, bash_result = _bash_tool_event(
        "toolu-delayed-commit",
        "tests && git commit -m delayed",
        "2026-08-07T10:00:00Z",
        "2026-08-07T10:03:00Z",
    )
    review_launch, review_result = _review_agent_event(
        "review-during-commit", "2026-08-07T10:01:00Z", "2026-08-07T10:02:00Z"
    )
    findings = _review_event("ReportFindings", timestamp="2026-08-07T10:01:30Z")

    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            f"{bash_start}\n{review_launch}\n{review_result}\n{bash_result}",
            session="delayed-head-change",
            subagent_transcripts=[("review-during-commit", findings)],
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"

    review_after_launch, review_after_result = _review_agent_event(
        "review-after-commit", "2026-08-07T10:04:00Z", "2026-08-07T10:05:00Z"
    )
    fresh_findings = _review_event("ReportFindings", timestamp="2026-08-07T10:04:30Z")
    fresh = _run_pre_pr_review_guard(
        tmp_path,
        f"{bash_start}\n{bash_result}\n{review_after_launch}\n{review_after_result}",
        session="completed-head-change",
        subagent_transcripts=[("review-after-commit", fresh_findings)],
    )

    assert json.loads(fresh) == {}


def test_pre_pr_review_guard_rejects_commit_newer_than_parent_review(tmp_path):
    """A later subagent commit must invalidate a parent-transcript review."""
    review = _review_event("ReportFindings", timestamp="2026-08-07T10:00:00Z")
    commit = _review_event(
        "Bash", "git commit -m subagent-change", "2026-08-07T10:01:00Z"
    )

    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            review,
            session="subagent-newer-commit",
            subagent_transcripts=[commit],
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "gh -R owner/repo pr create --fill",
        "gh --repo owner/repo pr create --fill",
    ],
)
def test_pre_pr_review_guard_recognizes_gh_repo_global_option(tmp_path, command):
    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "gh pr -R owner/repo create --fill",
        "gh pr --repo owner/repo create --fill",
    ],
)
def test_pre_pr_review_guard_recognizes_gh_repo_inherited_option(tmp_path, command):
    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "/usr/bin/gh pr create --fill",
        "/opt/homebrew/bin/gh pr create --fill",
        "sh -c 'gh pr create --fill'",
    ],
)
def test_pre_pr_review_guard_recognizes_path_and_wrapped_gh_commands(tmp_path, command):
    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_recognizes_shell_double_dash_pr_command(tmp_path):
    decision = json.loads(
        _run_pre_pr_review_guard(tmp_path, "", command="sh -c -- 'gh pr create --fill'")
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_recognizes_shell_double_dash_head_change(tmp_path):
    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            _review_event("ReportFindings"),
            command="sh -c -- 'git commit -m later' && gh pr create --fill",
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        '"gh" pr create --fill',
        "gh pr \\" + "\ncreate --fill",
    ],
)
def test_pre_pr_review_guard_recognizes_shell_quoted_pr_commands(tmp_path, command):
    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "if true; then gh pr create --fill; fi",
        "{ gh pr create --fill; }",
        "env gh pr create --fill",
        "command -- gh pr create --fill",
        "exec gh pr create --fill",
        "time gh pr create --fill",
        "time -p gh pr create --fill",
        "bash --norc -c 'gh pr create --fill'",
    ],
)
def test_pre_pr_review_guard_recognizes_shell_keywords_and_wrappers(tmp_path, command):
    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "/usr/bin/env -S 'gh pr create --fill'",
        "/usr/bin/env --split-string 'gh pr create --fill'",
        "/usr/bin/env --split-string='gh pr create --fill'",
    ],
)
def test_pre_pr_review_guard_recognizes_env_split_string_wrapper(tmp_path, command):
    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        'echo "$(gh pr create --fill)"',
        "echo `gh pr create --fill`",
    ],
)
def test_pre_pr_review_guard_recognizes_pr_creation_in_command_substitution(
    tmp_path, command
):
    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "cat <(gh pr create --fill)",
        "diff >(gh pr create --fill) expected",
    ],
)
def test_pre_pr_review_guard_recognizes_pr_creation_in_process_substitution(
    tmp_path, command
):
    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_recognizes_head_change_in_command_substitution(tmp_path):
    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            _review_event("ReportFindings"),
            command='gh pr create --title "$(git commit --allow-empty -m late)"',
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_denies_head_change_after_pr_creation(tmp_path):
    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            _review_event("ReportFindings"),
            command="gh pr create --fill && git commit -am late && git push",
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_recognizes_time_wrapped_head_change(tmp_path):
    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            _review_event("ReportFindings"),
            command="time git commit -m later && gh pr create --fill",
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("review_level", [None, "low", "medium"])
def test_pre_pr_review_guard_requires_high_review_level(tmp_path, review_level):
    transcript = _review_event("ReportFindings", review_level=review_level)

    decision = json.loads(_run_pre_pr_review_guard(tmp_path, transcript))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_accepts_high_review_level(tmp_path):
    transcript = _review_event("ReportFindings", review_level="high")

    assert json.loads(_run_pre_pr_review_guard(tmp_path, transcript)) == {}


def test_pre_pr_review_guard_ignores_nested_tool_shaped_output(tmp_path):
    transcript = "\n".join(
        [
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "structured_output": {
                                    "type": "tool_use",
                                    "id": "spoofed-findings",
                                    "name": "ReportFindings",
                                    "input": {"level": "high"},
                                },
                            }
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "unrelated-tool",
                                "content": {
                                    "type": "tool_result",
                                    "tool_use_id": "spoofed-findings",
                                },
                            }
                        ]
                    },
                    "toolUseResult": {"status": "completed"},
                }
            ),
        ]
    )

    decision = json.loads(_run_pre_pr_review_guard(tmp_path, transcript))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        '"git" commit -m later',
        'git -C "dir with spaces" commit -m later',
        "git -C repo \\" + "\ncommit -m later",
    ],
)
def test_pre_pr_review_guard_recognizes_shell_quoted_head_changes(tmp_path, command):
    transcript = "\n".join(
        [_review_event("ReportFindings"), _review_event("Bash", command)]
    )

    decision = json.loads(_run_pre_pr_review_guard(tmp_path, transcript))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        'echo "gh pr create"',
        "echo '$(gh pr create --fill)'",
        'echo "\\$(gh pr create --fill)"',
        "printf '%s\\n' 'gh pr create --fill'",
        "# gh pr create --fill\necho done",
        "# $(gh pr create --fill)\necho done",
    ],
)
def test_pre_pr_review_guard_ignores_inert_pr_command_text(tmp_path, command):
    assert json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command)) == {}


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'EOF'\ngh pr create --fill\nEOF",
        "cat <<EOF\ngh pr create --fill\nEOF",
        "cat <<-EOF\n\tgh pr create --fill\n\tEOF",
    ],
)
def test_pre_pr_review_guard_ignores_inert_heredoc_body_commands(tmp_path, command):
    assert json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command)) == {}


def test_pre_pr_review_guard_checks_expansions_in_unquoted_heredocs(tmp_path):
    command = "cat <<EOF\n$(gh pr create --fill)\nEOF"

    decision = json.loads(_run_pre_pr_review_guard(tmp_path, "", command=command))

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pre_pr_review_guard_fails_open_for_uncertain_inputs(tmp_path):
    missing = tmp_path / "missing.jsonl"
    payloads = [
        "{not-json}",
        json.dumps(
            {
                "session_id": "missing",
                "transcript_path": str(missing),
                "tool_input": {"command": "gh pr create"},
            }
        ),
    ]
    for payload in payloads:
        result = subprocess.run(
            [str(runtime_prep.PRE_PR_REVIEW_GUARD)],
            input=payload,
            capture_output=True,
            text=True,
            cwd=str(tmp_path),
            env={**os.environ, "TMPDIR": str(tmp_path)},
        )
        assert json.loads(result.stdout) == {}

    assert (
        json.loads(
            _run_pre_pr_review_guard(
                tmp_path, "{malformed transcript}", session="bad-transcript"
            )
        )
        == {}
    )
    assert (
        json.loads(
            _run_pre_pr_review_guard(
                tmp_path, "", session="no-python", PATH=str(tmp_path / "no-python-bin")
            )
        )
        == {}
    )


def test_pre_pr_review_guard_fails_open_when_payload_limit_is_exceeded(tmp_path):
    result = _run_pre_pr_review_guard(
        tmp_path,
        "",
        command="gh pr create --fill " + ("x" * 256),
        AUTOP_PRE_PR_REVIEW_GUARD_MAX_PAYLOAD_BYTES="128",
    )

    assert json.loads(result) == {}


@pytest.mark.parametrize(
    ("limit_name", "limit"),
    [
        ("AUTOP_PRE_PR_REVIEW_GUARD_MAX_TRANSCRIPT_BYTES", "32"),
        ("AUTOP_PRE_PR_REVIEW_GUARD_MAX_TRANSCRIPT_EVENTS", "1"),
    ],
)
def test_pre_pr_review_guard_fails_open_when_transcript_limit_is_exceeded(
    tmp_path, limit_name, limit
):
    transcript = "\n".join(
        [_review_event("Bash", "echo first"), _review_event("ReportFindings")]
    )

    result = _run_pre_pr_review_guard(
        tmp_path,
        transcript,
        session=f"limited-{limit_name}",
        **{limit_name: limit},
    )

    assert json.loads(result) == {}


def test_pre_pr_review_guard_fails_open_when_transcript_file_limit_is_exceeded(
    tmp_path,
):
    harmless_event = _review_event("Bash", "echo harmless")

    result = _run_pre_pr_review_guard(
        tmp_path,
        "",
        subagent_transcripts=[harmless_event, harmless_event],
        AUTOP_PRE_PR_REVIEW_GUARD_MAX_TRANSCRIPT_FILES="2",
    )

    assert json.loads(result) == {}


def test_pre_pr_review_guard_stops_denying_after_its_budget(tmp_path):
    decisions = [
        json.loads(
            _run_pre_pr_review_guard(
                tmp_path,
                "",
                session="review-budget",
                AUTOP_PRE_PR_REVIEW_GUARD_MAX_BLOCKS="2",
            )
        )
        for _ in range(4)
    ]

    assert [d["hookSpecificOutput"]["permissionDecision"] for d in decisions[:2]] == [
        "deny",
        "deny",
    ]
    assert decisions[2:] == [{}, {}]


def test_pre_pr_review_guard_scopes_budget_to_the_implement_attempt(tmp_path):
    """Claude sessions for one implement attempt share one bounded budget."""
    state_dir = tmp_path / "receiver-state" / "guards"
    scope = "example-org/autopilot-core#feat/issue-338"
    env = {
        "AUTOP_PRE_PR_REVIEW_GUARD_SCOPE": scope,
        "AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR": str(state_dir),
    }
    decisions = [
        json.loads(
            _run_pre_pr_review_guard(
                tmp_path,
                "",
                session=session,
                **env,
            )
        )
        for session in ("session-a", "session-a", "session-a", "session-b")
    ]

    assert [
        decision["hookSpecificOutput"]["permissionDecision"]
        for decision in decisions[:3]
    ] == ["deny", "deny", "deny"]
    assert decisions[3] == {}
    counter = state_dir / f"autop-pre-pr-review-{scope.encode().hex()}"
    assert list(state_dir.iterdir()) == [counter]
    assert counter.read_text() == "4"
    reason = decisions[1]["hookSpecificOutput"]["permissionDecisionReason"]
    assert "denial 2 of 3 for this implement attempt" in reason
    assert "allows PR creation after 3" in reason
    assert "persists across runs of this attempt" in reason


def test_pre_pr_review_guard_serializes_concurrent_scoped_denials(tmp_path):
    """Concurrent sessions of one attempt must not lose an increment.

    The scoped counter is shared across sessions, so an unsynchronized
    read-increment-write would let two simultaneous denials both read N and
    both write N+1 — silently widening the budget past MAX_BLOCKS.
    """
    state_dir = tmp_path / "receiver-state" / "guards"
    scope = "example-org/autopilot-core#feat/issue-338"
    runs = 8
    env = {
        "AUTOP_PRE_PR_REVIEW_GUARD_SCOPE": scope,
        "AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR": str(state_dir),
        "AUTOP_PRE_PR_REVIEW_GUARD_MAX_BLOCKS": str(runs),
    }

    with concurrent.futures.ThreadPoolExecutor(max_workers=runs) as pool:
        decisions = [
            json.loads(output)
            for output in pool.map(
                lambda index: _run_pre_pr_review_guard(
                    tmp_path, "", session=f"session-{index}", **env
                ),
                range(runs),
            )
        ]

    assert [
        decision["hookSpecificOutput"]["permissionDecision"] for decision in decisions
    ] == ["deny"] * runs
    counter = state_dir / f"autop-pre-pr-review-{scope.encode().hex()}"
    assert counter.read_text() == str(runs)
    # Every run must have seen a distinct position in the budget, so no two
    # sessions were handed the same denial number.
    numbered = sorted(
        int(
            decision["hookSpecificOutput"]["permissionDecisionReason"]
            .partition("This is denial ")[2]
            .partition(" of ")[0]
        )
        for decision in decisions
    )
    assert numbered == list(range(1, runs + 1))


def test_pre_pr_review_guard_waits_for_the_scoped_counter_lock(tmp_path):
    """The increment takes an exclusive lock, not merely an atomic-looking write."""
    state_dir = tmp_path / "receiver-state" / "guards"
    scope = "example-org/autopilot-core#feat/issue-338"
    state_dir.mkdir(parents=True)
    counter = state_dir / f"autop-pre-pr-review-{scope.encode().hex()}"
    counter.write_text("1")
    payload = {
        "session_id": "locked-session",
        "transcript_path": str(tmp_path / "locked-session.jsonl"),
        "tool_name": "Bash",
        "tool_input": {"command": "gh pr create --fill"},
    }
    (tmp_path / "locked-session.jsonl").write_text("")

    held = os.open(counter, os.O_RDWR)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        proc = subprocess.Popen(
            [str(runtime_prep.PRE_PR_REVIEW_GUARD)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd=str(tmp_path),
            env={
                **os.environ,
                "TMPDIR": str(tmp_path),
                "AUTOP_PRE_PR_REVIEW_GUARD_SCOPE": scope,
                "AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR": str(state_dir),
            },
        )
        proc.stdin.write(json.dumps(payload))
        proc.stdin.close()
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=2)
        assert counter.read_text() == "1", "incremented while the lock was held"
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)

    decision = json.loads(proc.stdout.read())
    proc.wait(timeout=30)
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert counter.read_text() == "2"


def test_pre_pr_review_guard_overwrites_a_longer_stale_count(tmp_path):
    """Writing in place must shorten the file, not leave trailing digits."""
    state_dir = tmp_path / "receiver-state" / "guards"
    scope = "example-org/autopilot-core#feat/issue-338"
    state_dir.mkdir(parents=True)
    counter = state_dir / f"autop-pre-pr-review-{scope.encode().hex()}"
    counter.write_text("9999")

    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            "",
            AUTOP_PRE_PR_REVIEW_GUARD_SCOPE=scope,
            AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR=str(state_dir),
            AUTOP_PRE_PR_REVIEW_GUARD_MAX_BLOCKS="100000",
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert counter.read_text() == "10000"


@pytest.mark.parametrize("corrupt", ("abc", "3x", "-1", "1 2", "\ufffd"))
def test_pre_pr_review_guard_fails_open_on_a_corrupt_counter(tmp_path, corrupt):
    """Unreadable persisted state is uncertainty, and uncertainty allows.

    Resetting a corrupt counter to 1 and denying again would hand the attempt a
    fresh full budget, so its total denials could exceed MAX_BLOCKS — the one
    bound this counter exists to enforce. The file is left untouched so the
    restart cannot happen on the next call either; the attempt's next reset
    point (new/recreated worktree, or a recorded PR) unlinks it.
    """
    state_dir = tmp_path / "receiver-state" / "guards"
    scope = "example-org/autopilot-core#feat/issue-338"
    state_dir.mkdir(parents=True)
    counter = state_dir / f"autop-pre-pr-review-{scope.encode().hex()}"
    counter.write_text(corrupt)

    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            "",
            AUTOP_PRE_PR_REVIEW_GUARD_SCOPE=scope,
            AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR=str(state_dir),
        )
    )

    assert decision == {}
    assert counter.read_text() == corrupt, "a corrupt counter must not be rewritten"


def test_pre_pr_review_guard_still_denies_on_an_empty_counter(tmp_path):
    """Empty is NOT corrupt: it is the fresh/just-cleared attempt, and denies.

    `O_CREAT` and `clear_pre_pr_review_guard_budget` both produce this state, so
    conflating it with corruption would allow the very first PR of every attempt
    and disable the guard outright.
    """
    state_dir = tmp_path / "receiver-state" / "guards"
    scope = "example-org/autopilot-core#feat/issue-338"
    state_dir.mkdir(parents=True)
    counter = state_dir / f"autop-pre-pr-review-{scope.encode().hex()}"
    counter.write_text("")

    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            "",
            AUTOP_PRE_PR_REVIEW_GUARD_SCOPE=scope,
            AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR=str(state_dir),
        )
    )

    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "denial 1 of 3" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert counter.read_text() == "1"


def test_pre_pr_review_guard_keeps_its_session_counter_without_scope(tmp_path):
    """Interactive and legacy callers retain the original TMPDIR keying."""
    decisions = [
        json.loads(_run_pre_pr_review_guard(tmp_path, "", session=session))
        for session in ("session-a", "session-a", "session-b")
    ]

    assert [
        decision["hookSpecificOutput"]["permissionDecision"] for decision in decisions
    ] == ["deny", "deny", "deny"]
    assert (tmp_path / f"autop-pre-pr-review-{b'session-a'.hex()}").read_text() == "2"
    assert (tmp_path / f"autop-pre-pr-review-{b'session-b'.hex()}").read_text() == "1"


def test_pre_pr_review_guard_fails_open_when_scoped_state_dir_cannot_be_created(
    tmp_path,
):
    state_dir = tmp_path / "not-a-directory"
    state_dir.write_text("file")

    decision = json.loads(
        _run_pre_pr_review_guard(
            tmp_path,
            "",
            AUTOP_PRE_PR_REVIEW_GUARD_SCOPE="example-org/autopilot-core#feat/issue-338",
            AUTOP_PRE_PR_REVIEW_GUARD_STATE_DIR=str(state_dir),
        )
    )

    assert decision == {}


def test_publish_guard_settings_installs_stop_hook():
    """The guard must reach the CLI as a Stop hook pointing at a real script —
    a typo here disables the whole protection silently."""
    settings = json.loads(runtime_prep.publish_guard_settings())
    command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]

    assert settings["hooks"]["Stop"][0]["hooks"][0]["type"] == "command"
    assert command.endswith("hooks/publish_guard.sh")
    assert os.path.exists(command), "publish_guard.sh is missing from the repo"
    assert os.access(command, os.X_OK), "publish_guard.sh is not executable"


def test_publish_guard_settings_scopes_pre_pr_review_to_implement_only():
    implement = json.loads(runtime_prep.publish_guard_settings(pre_pr_review=True))
    other = json.loads(runtime_prep.publish_guard_settings())

    assert "Stop" in implement["hooks"] and "PreToolUse" in implement["hooks"]
    assert implement["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    command = implement["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert command.endswith("hooks/pre_pr_review_guard.sh")
    assert os.path.exists(command) and os.access(command, os.X_OK)
    assert "Stop" in other["hooks"] and "PreToolUse" not in other["hooks"]
