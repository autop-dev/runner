"""Solo review jobs use local forge reads and publish agent reply files."""

import re
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from subprocess import CompletedProcess
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from autop_runner import gitenv
from autop_runner.credentials import broker
from autop_runner.executor import address_review as revise
from autop_runner.executor import (
    ci_verdict,
    gitops,
    pre_review,
    pre_review_builtin,
    review_diff,
    review_preflight,
    review_task,
    review_worktree,
)
from autop_runner.executor import review as reviewer
from autop_runner.executor import review_completion as completion
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import Conventions
from autop_runner.executor.routing import FlowRoute
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.forge import calls, solo

REPO = "local/product"
PR = 12
BRANCH = "feat/x"
HEAD, PUSHED, BASE = ("a" * 40, "b" * 40, "c" * 40)
BOT = "local-coder[bot]"
C = Conventions()
FINDING = "- [BLOCKING] one.py:1 — preserve the configured default (spec: FR-001)"
CONVERSATION = "The operator confirmed that the default is intentional."
AGENT = {"provider": "claude", "max_turns": 8}
REVISION = {
    "pr": PR,
    "branch": BRANCH,
    "feedback": FINDING,
    "trigger_comment_id": 42,
    "route": {"flow": "address_review", "full": AGENT},
    "bots": {"coder": BOT},
}
REVIEW = {
    "pr": {"number": PR, "head_sha": HEAD, "branch": BRANCH},
    "files": ["one.py"],
    "route": {"flow": "pr_review", "full": AGENT},
}
DIFF = (
    "diff --git a/one.py b/one.py\n"
    "--- a/one.py\n+++ b/one.py\n@@ -1 +1 @@\n"
    "-default = False\n+default = True\n"
)
NO_CHANGE = (
    f"{C.marker}\n{C.review_complete}\n"
    "<!-- autop-review-no-change trigger-comment-id=42 -->\n"
    "NO_CHANGE:\nreason: FR-001 keeps the configured default.\n"
)
DECLINE = (
    f"{C.marker}\n{C.review_complete}\n"
    "DECLINE:\nreason: The diff already preserves the default under FR-001.\n"
)


@pytest.fixture
def flows(monkeypatch, tmp_path):
    """Use the real Solo forge adapters with scripted Git and plane responses."""
    state = SimpleNamespace(
        head=HEAD, local=HEAD, posted=[], prompts=[], git_reads=[], operations=[]
    )
    comments = [{"id": 42, "body": CONVERSATION, "user": {"login": "operator"}}]
    pull = {
        "number": PR,
        "title": "Preserve the default",
        "body": "The change description.",
        "head": {"ref": BRANCH, "sha": HEAD},
        "base": {"ref": "main"},
    }

    def request(path, op, args):
        assert path == "/fake/forge.sock"
        assert args["number"] == PR
        state.operations.append(op)
        if op == "pull":
            return {"result": pull}
        if op == "issue_comments":
            return {"result": comments.copy()}
        assert op == "comment"
        if getattr(state, "refuse_comment", False):
            return {"error": "HTTP 403: stale lease"}
        body = args["body"]
        state.posted.append(body)
        comments.append({"id": 43, "body": body, "user": {"login": BOT}})
        return {"result": {"id": 43}}

    def local_git(name, env, *args):
        assert env["AUTOP_FORGE_GIT_DIR"] == str(tmp_path / "product.git")
        state.git_reads.append(args)
        if name == "compare_diff":
            assert args[-2:] == (f"{BASE}...{state.head}", "--")
            return solo.result(name, stdout=DIFF)
        assert name == "branch_ref"
        ref = args[-1]
        sha = state.head if ref == f"refs/heads/{BRANCH}" else BASE
        return solo.result(name, stdout=f"{ref} commit {sha}\n")

    def run(_route, wt, prompt, **kwargs):
        state.prompts.append(prompt)
        if hasattr(state, "agent"):
            return state.agent(wt)
        return RunOutcome(True, "Done", turns=3, returncode=0)

    def forbid_shell(*args, **kwargs):
        pytest.fail(f"Unexpected runner shell command: {args!r}")

    def worktree(*args, **kwargs):
        return tmp_path, None

    monkeypatch.setattr(gitenv, "RUNNER_PROFILE", "solo")
    monkeypatch.setattr(broker, "request_forge", request)
    monkeypatch.setattr(solo, "_git", local_git)
    monkeypatch.setattr(calls, "_run", forbid_shell)
    monkeypatch.setattr(gitops, "head_sha", lambda *a, **k: state.local)
    monkeypatch.setattr(gitops, "sh", lambda *a, **k: CompletedProcess([], 0, ""))
    monkeypatch.setattr(ci_verdict, "tracked", lambda *a, **k: False)
    monkeypatch.setattr(review_preflight, "prepare_with_recovery", worktree)
    monkeypatch.setattr(review_worktree, "review_worktree", worktree)
    monkeypatch.setattr(review_worktree, "freshen_for_job", lambda wt, *a, **k: wt)
    monkeypatch.setattr(review_worktree, "reset_review_worktree", lambda *a, **k: None)
    monkeypatch.setattr(
        review_worktree, "incomplete_review_outcome", lambda o, *a, **k: o
    )
    monkeypatch.setattr(revise.publication_push, "checkpoint", lambda o, *a, **k: o)
    monkeypatch.setattr(revise.gatedecl, "load", lambda *a, **k: (None, {}))
    monkeypatch.setattr(revise, "run_flow_agent", run)
    monkeypatch.setattr(pre_review, "run_flow_agent", run)
    monkeypatch.setattr(reviewer, "run_flow_agent", run)
    state.env = {
        "AUTOP_JOB_REPO": REPO,
        "AUTOP_FORGE_GIT_DIR": str(tmp_path / "product.git"),
        "AUTOP_TOKEN_SOCKET": "/fake/forge.sock",
    }
    state.settings = RuntimeSettings(state_dir=tmp_path / "state", profile="solo")
    state.abort = Event()
    state.worktree = tmp_path
    return state


def _session(packet, state):
    return SimpleNamespace(
        job={"job_id": "job", "repo": {"full_name": REPO}},
        packet=packet,
        abort=state.abort,
        sink=Mock(),
    )


def _revise(state, **fields):
    return revise._run(
        _session(REVISION | fields, state),
        state.settings,
        REPO,
        state.worktree,
        state.env,
        (),
    )


def _repair(state):
    return pre_review.compute_pre_review(
        REVIEW,
        REPO,
        review=None,
        env=state.env,
        repair=pre_review.RepairContext(
            repo=REPO,
            pr=PR,
            branch=BRANCH,
            repo_dir=state.worktree,
            env=state.env,
            settings=state.settings,
            route=FlowRoute.from_wire({"flow": "implement", "full": AGENT}),
            conventions=C,
            coder_bot=BOT,
            cancel=state.abort,
        ),
        prepared_review=(
            RunOutcome(True, f"VERDICT: REQUEST_CHANGES\n\n{FINDING}"),
            False,
        ),
    )


def _write_reply(wt, body):
    path = wt / completion.REPLY_FILE
    path.parent.mkdir(exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return RunOutcome(True, "Wrote the reply.", turns=3, returncode=0)


@pytest.mark.parametrize("source", ["review", "mention"])
def test_revision_prompt_has_findings_and_conversation_and_no_gh(flows, source):
    _revise(flows, source=source)
    prompt = flows.prompts[0]
    assert FINDING in prompt
    assert CONVERSATION in prompt
    assert "UNTRUSTED EVIDENCE" in prompt
    assert ".autop/reply.md" in prompt
    assert not re.search(r"\bgh\b", prompt)
    assert "Waits-on" not in prompt


def test_pushed_fix_reports_pushed(flows):
    def push(_wt):
        flows.head = flows.local = PUSHED
        return RunOutcome(
            True, "Pushed.", turns=3, returncode=0, pushed=True, pushed_sha=PUSHED
        )

    flows.agent = push
    outcome = _revise(flows)
    assert outcome.state == "succeeded"
    assert outcome.detail["completion"]["effect"] == "pushed"
    assert outcome.detail["pushed_sha"] == PUSHED
    assert not flows.posted


@pytest.mark.parametrize("subtype", ["success", "completion_missing"])
def test_no_change_reply_file_is_posted_and_accepted(flows, subtype):
    def reply(wt):
        _write_reply(wt, NO_CHANGE)
        return RunOutcome(
            subtype == "success", "Done", subtype=subtype, turns=3, returncode=0
        )

    flows.agent = reply
    outcome = _revise(flows)
    assert outcome.state == "succeeded"
    assert outcome.detail["completion"] == {"effect": "reply", "reply_id": "43"}
    assert flows.posted == [NO_CHANGE]
    assert not (flows.worktree / completion.REPLY_FILE).exists()
    assert flows.operations.index("comment") < len(flows.operations) - 1
    assert flows.operations[-1] == "issue_comments"


def test_solo_continuation_posts_no_change_reply_after_turn_exhaustion(
    flows, monkeypatch
):
    def initial_run(_route, _wt, prompt, *, sink, **kwargs):
        flows.prompts.append(prompt)
        sink.update(
            provider_attempts=[{"tier": "full", "runtime": "claude"}],
            session_id="review-session",
            final_provider="claude",
        )
        return RunOutcome(True, "Done", turns=3, returncode=0)

    def resumed_run(wt, prompt, *, max_turns, extra_args, **kwargs):
        assert max_turns == 1
        assert extra_args == ["--resume", "review-session"]
        assert ".autop/reply.md" in prompt
        _write_reply(wt, NO_CHANGE)
        return RunOutcome(False, "", subtype="error_max_turns", turns=1, returncode=0)

    monkeypatch.setattr(revise, "run_flow_agent", initial_run)
    monkeypatch.setattr(completion, "run_agent", resumed_run)

    outcome = _revise(flows)

    assert len(flows.prompts) == 1
    assert outcome.state == "succeeded"
    assert outcome.detail["consumed"] is True
    assert outcome.detail["completion"] == {"effect": "reply", "reply_id": "43"}
    assert flows.posted == [NO_CHANGE]
    assert not (flows.worktree / completion.REPLY_FILE).exists()


def test_repair_decline_file_reports_declined(flows):
    flows.agent = lambda wt: _write_reply(wt, DECLINE)
    report = _repair(flows)
    assert "fix" in report, report
    assert report["fix"]["ok"] and report["fix"]["declined"]
    assert flows.posted == [DECLINE]
    assert not (flows.worktree / completion.REPLY_FILE).exists()
    prompt = flows.prompts[0]
    assert FINDING in prompt and CONVERSATION in prompt
    assert ".autop/reply.md" in prompt
    assert not re.search(r"\bgh\b", prompt)


@pytest.mark.parametrize(
    "body",
    [
        "Unmarked reply.",
        NO_CHANGE.replace("comment-id=42", "comment-id=99"),
        NO_CHANGE.replace("FR-001 keeps the configured default.", ""),
        NO_CHANGE.replace(C.marker, f"{C.marker} extra"),
    ],
)
def test_malformed_reply_file_posts_nothing(flows, body):
    flows.agent = lambda wt: _write_reply(wt, body)
    outcome = _revise(flows)
    assert outcome.state == "failed"
    assert outcome.detail["run"]["subtype"] == "completion_missing"
    assert "comment" not in flows.operations


def test_reply_file_is_fresh_and_the_plane_still_decides_if_it_was_posted(flows):
    _write_reply(flows.worktree, NO_CHANGE)
    outcome = _revise(flows)
    assert outcome.detail["run"]["subtype"] == "completion_missing"
    assert "comment" not in flows.operations
    flows.refuse_comment = True
    flows.agent = lambda wt: _write_reply(wt, NO_CHANGE)
    outcome = _revise(flows)
    assert outcome.detail["run"]["subtype"] == "completion_missing"
    assert flows.operations.count("comment") == 1
    assert not flows.posted


def test_cancelled_revision_does_not_post_a_reply(flows):
    def cancel(wt):
        flows.abort.set()
        return _write_reply(wt, NO_CHANGE)

    flows.agent = cancel
    _revise(flows)
    assert "comment" not in flows.operations


def test_reply_to_a_revision_with_a_moved_head_is_not_posted(flows):
    def move_head(wt):
        flows.head = PUSHED
        return _write_reply(wt, NO_CHANGE)

    flows.agent = move_head
    assert _revise(flows).state == "failed"
    assert "comment" not in flows.operations


@pytest.mark.parametrize("kind", ["feature", "pre_review", "promotion", "builtin"])
def test_reviewer_prompts_have_no_gh(kind):
    environment = reviewer.environment_paragraph(
        HEAD, Path("/work/repo"), Path("/work/spec"), solo=True
    )
    if kind == "builtin":
        prompt, _ = pre_review_builtin.builtin_verdict_prompt(
            {},
            "",
            12,
            100_000,
            "context",
            solo=True,
        )
        prompt += environment
    else:
        prompt = reviewer.reviewer_prompt(
            "context", kind=kind, environment=environment, solo=True
        )
    assert "change request of the local repository" in prompt
    assert not re.search(r"\bgh\b", prompt)
    assert "VERDICT: APPROVE" in prompt


def test_cloud_prompts_are_byte_identical(monkeypatch):
    def result(text):
        return lambda *a, **k: CompletedProcess([], 0, text)

    monkeypatch.setattr(calls, "pr_title_body", result("Title\n\nBody"))
    monkeypatch.setattr(calls, "pr_diff", result("diff\n"))
    packet = {"pr": PR, "branch": BRANCH, "trigger_comment_id": 42}
    env = reviewer.environment_paragraph(HEAD, Path("/work/repo"), Path("/work/spec"))
    inline = reviewer.environment_paragraph("", None)
    contract = completion.completion_contract(BRANCH, 42, C)
    instruction = completion.continuation_instruction(
        completion.NO_REPLY, unchanged_head=True
    )
    prompts = {
        "revision": review_task.build_task(packet, REPO, C),
        "mention": review_task.build_task(
            dict(packet, source="mention", mention_author="operator"), REPO, C
        ),
        "revision_continuation": completion.continuation_prompt(instruction, contract),
        "repair": pre_review.fix_outcome_contract(C, PR, REPO, BRANCH),
        "reviewer": reviewer.reviewer_prompt("context", environment=env),
        "pre_reviewer": reviewer.reviewer_prompt(
            "context", kind="pre_review", environment=inline
        ),
        "promotion": reviewer.reviewer_prompt("context", kind="promotion"),
        "builtin": pre_review_builtin.builtin_verdict_prompt(
            {}, "", 12, 100000, "context"
        )[0],
        "diff": review_diff.build_context(REPO, PR),
    }
    # Captured from the unmodified integration branch with these fixed inputs.
    assert {
        name: sha256(value.encode()).hexdigest() for name, value in prompts.items()
    } == {
        "revision": "fe04e68d94c11c92f84495618fc1732675a616cbdea08eea188da31aca9bcc34",
        "mention": "4c56b55a443ed5d48cf16bfaea0cb9000baacc9d9dcb72d358569624ac980d43",
        "revision_continuation": "26bd5b2be29a0a739ac5124bd3090deffe82da2a52f1385c57a9ddc0095b5dff",
        "repair": "196875dfb34805208388f489f624962eb2d15edd5958dd255aa259e73fc15066",
        "reviewer": "95a2b766bcc00d70a20bb17cd7f5917a08029ccf0cf8a71943d8a7da3aaf151a",
        "pre_reviewer": "487a7c2139b2755db42450786906ad5b96d6cfc6ba56a0d402f322faba2706c5",
        "promotion": "989fa2043b16c6f4630667de8bbeab3bf9b2faf575f452d1f10529a167cf7db1",
        "builtin": "4de6adeea48a5fca40134a7672597543fe12db4dec130670d4f1b02ea5f76d26",
        "diff": "411298d009530d7888b82af3a1aed923407c72c7384e147cdc8fd8b7d9ed5178",
    }


def test_review_job_reports_a_verdict_from_local_reads(flows, monkeypatch):
    @contextmanager
    def job_context(*args, **kwargs):
        yield flows.env, (), None

    @contextmanager
    def checkout(*args, **kwargs):
        yield SimpleNamespace(path=flows.worktree)

    monkeypatch.setattr(reviewer.read_repos, "job_context", job_context)
    monkeypatch.setattr(reviewer, "head_checkout", checkout)
    flows.agent = lambda wt: RunOutcome(True, "VERDICT: APPROVE")
    outcome = reviewer.make_pr_review_executor(None, flows.settings)(
        _session(REVIEW, flows)
    )
    assert outcome.state == "succeeded"
    assert outcome.detail["verdict"]["verdict"] == "APPROVE"
    assert outcome.detail["verdict"]["head_sha"] == HEAD
    assert DIFF.strip() in flows.prompts[0]
    assert f"Change request #{PR} in {REPO}" in flows.prompts[0]
    assert not re.search(r"\bgh\b", flows.prompts[0])
    assert any(args[0] == "diff" for args in flows.git_reads)
    assert not flows.posted
