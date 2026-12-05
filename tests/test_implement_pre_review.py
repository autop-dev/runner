"""A configured pre-review is a gate on creating the PR, including repairs."""

import json
import pathlib
import threading
import types

import pytest

from autop_runner.executor import gatedecl, rubric
from autop_runner.executor import implement_pre_review as local
from autop_runner.executor.gatedecl import Declaration, Gate
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import declared_gates_block
from tests.test_implement import git, world  # noqa: F401

SHA = "a" * 40
FIXED = "b" * 40
BLOCKER = "VERDICT: REQUEST_CHANGES\n- [BLOCKING] a.py:1 — incorrect result"


def test_repair_is_reviewed_again_before_publication():
    calls = []
    heads = iter([SHA, FIXED])
    answers = iter([BLOCKER, "VERDICT: APPROVE\nNo blockers."])

    def snapshot():
        head = next(heads)
        calls.append(("snapshot", head))
        return head, "context", ["a.py"]

    def review(context, **kwargs):
        calls.append(("review", context))
        return RunOutcome(True, next(answers))

    def repair(findings):
        calls.append(("repair", findings))
        return RunOutcome(True, "fixed")

    result = local.gate(snapshot, review, repair, cancelled=lambda: False)
    assert result.approved and result.head == FIXED
    assert [c[0] for c in calls] == [
        "snapshot",
        "review",
        "repair",
        "snapshot",
        "review",
    ]


@pytest.mark.parametrize(
    "answer",
    [
        "DECLINE: spec permits it",
        "VERDICT: REQUEST_CHANGES\n" + "- [BLOCKING] a.py:1 — bug",
    ],
)
def test_decline_or_unresolved_blocker_cannot_open_the_gate(answer):
    reviews = iter([BLOCKER, answer])
    result = local.gate(
        lambda: (SHA, "context", ["a.py"]),
        lambda *a, **k: RunOutcome(True, next(reviews)),
        lambda findings: RunOutcome(True, "DECLINE: spec permits it"),
        cancelled=lambda: False,
        max_repairs=1,
    )
    assert not result.approved


@pytest.mark.parametrize(
    "answer",
    [
        RunOutcome(False, "timeout", subtype="timeout"),
        RunOutcome(True, "no verdict"),
        RunOutcome(True, "VERDICT: APPROVE\n- [BLOCKING] a.py:1 — bug"),
    ],
)
def test_failure_invalid_verdict_and_contradictory_approval_keep_gate_closed(answer):
    result = local.gate(
        lambda: (SHA, "context", ["a.py"]),
        lambda *a, **k: answer,
        lambda findings: RunOutcome(False, "repair failed"),
        cancelled=lambda: False,
    )
    assert not result.approved


def test_cancellation_after_review_never_approves():
    cancel = threading.Event()

    def review(*a, **k):
        cancel.set()
        return RunOutcome(True, "VERDICT: APPROVE")

    assert not local.gate(
        lambda: (SHA, "context", ["a.py"]),
        review,
        lambda findings: pytest.fail("repair after cancellation"),
        cancelled=cancel.is_set,
    ).approved


def test_invocation_budget_covers_all_review_and_repair_rounds():
    calls = []
    result = local.gate(
        lambda: (SHA, "context", ["a.py"]),
        lambda *a, **k: calls.append("review") or RunOutcome(True, BLOCKER),
        lambda findings: calls.append("repair") or RunOutcome(True, "fixed"),
        cancelled=lambda: False,
        max_invocations=1,
    )
    assert not result.approved and calls == ["review"]


def test_every_complete_file_chunk_must_be_reviewed():
    def patch(name):
        return (
            f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-old\n+"
            + "x" * 200
            + "\n"
        )

    seen = []
    context = "Summary\n=== DIFF ===\n" + patch("a.py") + patch("b.py")
    result = local.gate(
        lambda: (SHA, context, ["a.py", "b.py"]),
        lambda context, **kw: (
            seen.append(context) or RunOutcome(True, "VERDICT: APPROVE")
        ),
        lambda *a: pytest.fail("unexpected repair"),
        cancelled=lambda: False,
        input_max_chars=400,
    )
    assert result.approved and len(seen) == 2
    assert patch("a.py") in seen[0] and patch("b.py") in seen[1]


@pytest.mark.parametrize(
    "files,limit", [(["a.py", "missing.py"], 1000), (["a.py"], 40)]
)
def test_missing_or_oversized_diff_coverage_cannot_approve(files, limit):
    context = (
        "Summary\n=== DIFF ===\ndiff --git a/a.py b/a.py\n"
        "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    )
    result = local.gate(
        lambda: (SHA, context, files),
        lambda *a, **k: pytest.fail("review of incomplete diff"),
        lambda *a: pytest.fail("repair of incomplete diff"),
        cancelled=lambda: False,
        input_max_chars=limit,
    )
    assert not result.approved


def test_oversized_file_keeps_the_local_pre_review_gate_closed():
    context = (
        "Summary\n=== DIFF ===\ndiff --git a/generated.json b/generated.json\n"
        "--- a/generated.json\n+++ b/generated.json\n+" + "x" * 220_000 + "\n"
    )
    result = local.gate(
        lambda: (SHA, context, ["generated.json"]),
        lambda *a, **k: pytest.fail("reviewed an oversized local diff"),
        lambda *a: pytest.fail("repaired an oversized local diff"),
        cancelled=lambda: False,
    )

    assert not result.approved
    assert result.reason == (
        "pre-review input exceeds the complete-file runtime-safe limit"
    )


def _write_pr(root, body):
    directory = root / ".autop"
    directory.mkdir(exist_ok=True)
    (directory / "pr.md").write_text(f"feat: short description\n{body}")


def test_pr_description_measures_the_human_part(tmp_path):
    prefix = "Closes #7\n"
    exact = prefix + "x" * (local.PR_SUMMARY_MAX - len(prefix.encode()))
    details = "<details>" + "y" * 3_000 + "</details>"
    _write_pr(tmp_path, exact + details)

    title, body = local.pr_description(tmp_path, 7)
    assert title == "feat: short description"
    assert local.human_part(body) == exact
    assert local.human_part("the whole body") == "the whole body"

    _write_pr(tmp_path, exact)
    assert local.pr_description(tmp_path, 7)[1] == exact

    _write_pr(tmp_path, exact + "x" + details)
    with pytest.raises(local.DescriptionTooLong, match=r"2049 bytes.*2048"):
        local.pr_description(tmp_path, 7)


def test_closes_inside_details_is_a_missing_reference(tmp_path):
    _write_pr(tmp_path, "Summary\n<details>\nCloses #7\n</details>")

    with pytest.raises(ValueError, match="closing issue reference"):
        local.pr_description(tmp_path, 7)


def test_gate_repairs_an_oversized_description_then_publishes():
    calls = []
    finding = local.DescriptionTooLong(
        "[BLOCKING] PR description: 3000 bytes; move evidence under <details>"
    )

    def snapshot():
        calls.append("snapshot")
        if calls.count("snapshot") == 1:
            raise finding
        return SHA, "context", ["a.py"]

    def repair(message):
        calls.append(("repair", message))
        return RunOutcome(True, "shortened")

    result = local.gate(
        snapshot,
        lambda *a, **k: RunOutcome(True, "VERDICT: APPROVE"),
        repair,
        cancelled=lambda: False,
    )

    assert result == local.Approval(True, SHA, "approved")
    assert ("repair", str(finding)) in calls


def test_gate_gives_up_on_an_oversized_description_after_the_budget():
    repairs = []

    def snapshot():
        raise local.DescriptionTooLong("description exceeds the 2048-byte ceiling")

    result = local.gate(
        snapshot,
        lambda *a, **k: pytest.fail("oversized description reached review"),
        lambda finding: repairs.append(finding) or RunOutcome(True, "still too long"),
        cancelled=lambda: False,
        max_repairs=1,
    )

    assert not result.approved
    assert "ceiling" in result.reason
    assert repairs == ["description exceeds the 2048-byte ceiling"]


def test_compliance_table_is_found_inside_details(tmp_path):
    spec = "Spec: autop-dev/control@abc:specs/067/spec.md#user-story-4"
    body = f"""What changed and why.

## Verify
- Run the tests.

Closes #7
{spec}

<details>
<summary>Autop evidence</summary>

{rubric.COMPLIANCE_OPEN}
| Requirement | Status | Evidence |
|---|---|---|
| FR-005 | PASS | tests/test_prompts.py |
{rubric.COMPLIANCE_CLOSE}
</details>"""
    _write_pr(tmp_path, body)

    _, parsed = local.pr_description(tmp_path, 7)
    assert "Closes #7" in local.human_part(parsed)
    assert spec in local.human_part(parsed)
    assert "| FR-005 | PASS | tests/test_prompts.py |" in rubric.compliance_table(
        parsed
    )


@pytest.fixture
def implementation(world, monkeypatch):  # noqa: F811
    agent = world.tmp / "claude"
    pr_body = world.tmp / "pre-review-pr-body.txt"
    pr_body.write_text("Closes #7\n\nValidation: gates passed.\n")
    script = agent.read_text().replace(
        'if scenario == "commit_only":',
        'if scenario == "commit_only":\n'
        '    pathlib.Path(".autop/pr.md").write_text("feat: implement story\\n" + '
        f"pathlib.Path({str(pr_body)!r}).read_text())",
    )
    agent.write_text(script)
    world.pre_review_pr_body = pr_body

    def refs(repo, pr, env=None):
        return {
            "sha": git(world.origin, "rev-parse", "feat/issue-7"),
            "branch": "feat/issue-7",
            "base": "main",
            "head_repo": "acme/app",
            "state": "open",
        }

    monkeypatch.setattr(local.publication, "pr_refs", refs)
    return world


PRE = {
    "route": {"flow": "pre_review", "full": {"provider": "claude", "model": "sonnet"}}
}


@pytest.mark.parametrize("use_declaration", [False, True])
def test_real_implementation_repairs_then_reviews_before_creating_pr(
    implementation, monkeypatch, use_declaration
):
    order = []
    declaration = Declaration(
        (
            Gate("lint", "ruff check .", "local", None, None),
            Gate("functions", "pytest fns", "ci", "Functions tests", None),
        )
    )
    if use_declaration:
        monkeypatch.setattr(gatedecl, "load", lambda *args: (declaration, {}))

    def reviewer(context, **kwargs):
        state = json.loads((implementation.tmp / "gh.json").read_text())
        assert not state["prs"], "PR existed before pre-review approval"
        assert "\n=== DIFF ===\n" in context
        order.append("review")
        return RunOutcome(True, BLOCKER if len(order) == 1 else "VERDICT: APPROVE")

    def factory(route, *args, **kwargs):
        assert 0 < route.timeout_seconds <= 5
        return reviewer

    monkeypatch.setattr(local, "make_reviewer", factory)

    def repair(route, wt, prompt, **kwargs):
        assert "Do not create a PR" in prompt
        assert kwargs["env"]["AUTOP_DEFER_PR"] == "1"
        if use_declaration:
            assert declared_gates_block(declaration, "main") in prompt
            assert "and all repository gates" not in prompt
        else:
            assert "and all repository gates" in prompt
            assert "These gates are declared in" not in prompt
        (wt / "feature.py").write_text("print('fixed')\n")
        git(wt, "add", "feature.py")
        git(
            wt,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "fix: blocker",
        )
        order.append("repair")
        return RunOutcome(True, "fixed")

    monkeypatch.setattr(local, "run_flow_agent", repair)
    result = implementation.run(
        "commit_only", pre_review={"route": {**PRE["route"], "timeout_seconds": 5}}
    )
    assert result.report["action"] == "complete", result.report
    assert order == ["review", "repair", "review"]
    detail = result.report["outcome"]
    assert detail["pre_review"] == {
        "verdict": "APPROVE",
        "head_sha": detail["head_sha"],
    }
    creates = [
        c["argv"] for c in result.gh["calls"] if c["argv"][:2] == ["pr", "create"]
    ]
    assert len(creates) == 1
    assert "[BLOCKING]" not in creates[0][creates[0].index("--body") + 1]
    assert "Validation: gates passed." in creates[0][creates[0].index("--body") + 1]
    assert (
        git(implementation.origin, "show", "feat/issue-7:feature.py")
        == "print('fixed')"
    )


def _description_body(size):
    closing = "Closes #7\n"
    return closing + "x" * (size - len(closing.encode()))


def test_finish_repairs_3000_byte_description_then_reviews_and_publishes(
    implementation, monkeypatch
):
    implementation.pre_review_pr_body.write_text(_description_body(3_000))
    order = []

    def reviewer(context, **kwargs):
        assert not json.loads((implementation.tmp / "gh.json").read_text())["prs"]
        wt = implementation.clone.parent / "app--feat-issue-7"
        assert len(local.human_part(local.pr_description(wt, 7)[1]).encode()) == 1_900
        order.append("review")
        return RunOutcome(True, "VERDICT: APPROVE")

    monkeypatch.setattr(local, "make_reviewer", lambda *a, **k: reviewer)

    def repair(route, wt, prompt, **kwargs):
        assert "3000 bytes" in prompt
        assert "ceiling is 2048" in prompt
        assert "Move the compliance table" in prompt
        _write_pr(wt, _description_body(1_900))
        order.append("description repair")
        return RunOutcome(True, "shortened the description")

    monkeypatch.setattr(local, "run_flow_agent", repair)
    result = implementation.run("commit_only", pre_review=PRE)

    assert result.report["action"] == "complete", result.report
    assert order == ["description repair", "review"]
    create = next(
        call["argv"]
        for call in result.gh["calls"]
        if call["argv"][:2] == ["pr", "create"]
    )
    published = create[create.index("--body") + 1]
    assert len(local.human_part(published).encode()) == 1_900
    assert result.report["outcome"]["pre_review"]["verdict"] == "APPROVE"


def test_finish_shares_repair_budget_and_reports_oversize_exhaustion(
    implementation, monkeypatch
):
    implementation.pre_review_pr_body.write_text(_description_body(3_000))
    order = []

    def reviewer(context, **kwargs):
        order.append("review")
        return RunOutcome(True, BLOCKER)

    monkeypatch.setattr(local, "make_reviewer", lambda *a, **k: reviewer)

    def repair(route, wt, prompt, **kwargs):
        if "3000 bytes" in prompt:
            order.append("description repair")
            _write_pr(wt, _description_body(1_900))
        else:
            order.append("blocker repair")
            _write_pr(wt, _description_body(3_000))
        return RunOutcome(True, "repair complete")

    monkeypatch.setattr(local, "run_flow_agent", repair)
    result = implementation.run("commit_only", pre_review=PRE)

    assert result.report["action"] == "fail"
    assert order == ["description repair", "review", "blocker repair"]
    run = result.report["outcome"]["run"]
    assert run["subtype"] == "pre_review_failed"
    assert run["result"] == "PR description over its ceiling after the repair budget"
    assert result.report["outcome"]["pr"] is None
    assert result.gh["prs"] == {}
    assert not any(call["argv"][:2] == ["pr", "create"] for call in result.gh["calls"])


@pytest.mark.parametrize(
    "answer",
    [RunOutcome(False, "timeout", subtype="timeout"), RunOutcome(True, BLOCKER)],
)
def test_real_implementation_keeps_work_unpublished_when_review_cannot_pass(
    implementation, monkeypatch, answer
):
    monkeypatch.setattr(local, "make_reviewer", lambda *a, **k: lambda *a, **k: answer)
    monkeypatch.setattr(
        local,
        "run_flow_agent",
        lambda *a, **k: RunOutcome(True, "DECLINE: not changing it"),
    )
    result = implementation.run("commit_only", pre_review=PRE)
    assert result.report["action"] == "fail"
    assert result.report["outcome"]["run"]["subtype"] == "pre_review_failed"
    assert result.gh["prs"] == {}
    assert not any(c["argv"][:2] == ["pr", "create"] for c in result.gh["calls"])


@pytest.mark.parametrize("where", ["review", "repair"])
def test_a_login_fault_in_the_local_gate_stays_a_provider_auth_fault(
    implementation, monkeypatch, where
):
    # Spec 029 US3 scenario 5 / FR-013: a refused reviewer or repair login is
    # an unpublished provider_auth_fault, not `pre_review_failed`, so the
    # worker finds the runtime to probe again; the worktree is kept.
    from autop_runner.executor.provider_auth import fault_runtime

    fault = RunOutcome(
        False,
        "",
        subtype="provider_auth_fault",
        provider="codex",
        terminal_reason="stderr: 401 Unauthorized",
    )
    review = fault if where == "review" else RunOutcome(True, BLOCKER)
    monkeypatch.setattr(local, "make_reviewer", lambda *a, **k: lambda *a, **k: review)
    monkeypatch.setattr(local, "run_flow_agent", lambda *a, **k: fault)
    result = implementation.run("commit_only", pre_review=PRE)
    assert result.report["action"] == "fail"
    run = result.report["outcome"]["run"]
    assert run["subtype"] == "provider_auth_fault" and run["provider"] == "codex"
    assert run["terminal_reason"] == "stderr: 401 Unauthorized"
    assert fault_runtime(result.report["outcome"]) == "codex"
    assert result.gh["prs"] == {}
    assert pathlib.Path(result.report["outcome"]["worktree_path"]).is_dir()


def test_agent_cannot_create_pr_ahead_of_runner_gate(implementation):
    result = implementation.run("pr", pre_review=PRE)
    assert result.report["action"] == "fail"
    assert result.gh["prs"] == {}
    assert not any(c["argv"][:2] == ["pr", "create"] for c in result.gh["calls"])


def test_retry_can_publish_a_kept_commit_after_independent_approval(
    implementation, monkeypatch
):
    monkeypatch.setattr(
        local,
        "make_reviewer",
        lambda *a, **k: lambda *a, **k: RunOutcome(False, "unavailable"),
    )
    failed = implementation.run("commit_only", pre_review=PRE)
    head = failed.report["outcome"]["head_sha"]
    assert not failed.gh["prs"]
    monkeypatch.setattr(
        local,
        "make_reviewer",
        lambda *a, **k: lambda *a, **k: RunOutcome(True, "VERDICT: APPROVE"),
    )
    retry = implementation.run("no_change", pre_review=PRE, owned_branch_heads=[head])
    assert retry.report["action"] == "complete", retry.report
    assert retry.report["outcome"]["pre_review"]["head_sha"] == head
    assert git(implementation.origin, "rev-parse", "feat/issue-7") == head


@pytest.mark.parametrize(
    "change",
    [
        "dirty",
        "moved",
        "description",
        "hold",
        "cancel",
        "deadline",
        "exception",
        "unsafe",
    ],
)
def test_changes_during_review_withhold_pr_creation(
    implementation, monkeypatch, change
):
    expired = False
    monotonic = local.time.monotonic
    monkeypatch.setattr(
        local,
        "time",
        types.SimpleNamespace(
            monotonic=lambda: monotonic() + (1_000_000 if expired else 0)
        ),
    )

    def make_reviewer(*args, **kwargs):
        def review(context, **unused):
            nonlocal expired
            assert "Do the thing" in context  # unpinned acceptance context is included
            if change == "cancel":
                kwargs["cancel"].set()
            elif change == "deadline":
                expired = True
            elif change == "exception":
                raise RuntimeError("private diagnostic must stay local")
            elif change == "unsafe":
                from autop_runner.gitenv import UnsafeRepositoryConfig

                raise UnsafeRepositoryConfig("remote.origin.uploadpack")
            elif change == "hold":
                state = implementation.tmp / "gh.json"
                data = json.loads(state.read_text())
                data["labels"] = [{"name": "needs-human"}]
                state.write_text(json.dumps(data))
            else:
                worktrees = git(implementation.clone, "worktree", "list", "--porcelain")
                wt = next(
                    pathlib.Path(line.removeprefix("worktree "))
                    for line in worktrees.splitlines()
                    if line.startswith("worktree ")
                    and (
                        pathlib.Path(line.removeprefix("worktree ")) / ".autop/pr.md"
                    ).exists()
                )
                if change == "description":
                    (wt / ".autop/pr.md").write_text("Changed title\n\nCloses #7\n")
                else:
                    (wt / "feature.py").write_text("print('changed after snapshot')\n")
                if change == "moved":
                    git(wt, "add", "feature.py")
                    git(
                        wt,
                        "-c",
                        "user.name=t",
                        "-c",
                        "user.email=t@t",
                        "commit",
                        "-qm",
                        "move head",
                    )
            return RunOutcome(True, "VERDICT: APPROVE")

        return review

    monkeypatch.setattr(local, "make_reviewer", make_reviewer)
    result = implementation.run("commit_only", pre_review=PRE)
    assert result.report["action"] == "fail", result.report
    assert result.gh["prs"] == {}
    assert "private diagnostic" not in str(result.report)
    if change == "unsafe":
        assert result.report["outcome"]["reason"] == (
            "unsafe repository configuration: remote.origin.uploadpack"
        )


def test_exact_sha_recovery_cannot_create_a_pr_without_local_review(implementation):
    result = implementation.run(
        "commit_only", pre_review=PRE, recover={"sha": SHA, "branch": "feat/issue-7"}
    )
    assert result.report["action"] == "fail"
    assert result.report["outcome"]["run"]["subtype"] == "pre_review_failed"
    assert not result.gh.get("prs")


def test_timeout_cannot_create_a_recovery_draft(implementation, monkeypatch):
    from autop_runner.executor import implement

    monkeypatch.setattr(
        implement,
        "run_flow_agent",
        lambda *a, **k: RunOutcome(False, "timeout", subtype="timeout"),
    )
    monkeypatch.setattr(
        local, "make_reviewer", lambda *a, **k: pytest.fail("review after timeout")
    )
    result = implementation.run("commit_only", pre_review=PRE)
    assert result.report["action"] == "fail"
    assert not result.gh.get("prs")


def test_deferred_contract_keeps_gates_and_human_handoff_without_requiring_pr():
    from autop_runner.executor.prompts import Conventions, implement_contract

    prompt = implement_contract(Conventions(), defer_pr=True)
    assert "/code-review high" in prompt and "rerun" in prompt.lower()
    assert "human-task" in prompt and "dependencies/blocked_by" in prompt
    assert "Do not create a PR" in prompt and ".autop/pr.md" in prompt
    assert "a run that ends without its PR open has failed" not in prompt


@pytest.mark.parametrize("defer_pr", [False, True])
def test_implement_contract_hands_remote_ci_to_plane(defer_pr):
    from autop_runner.executor.prompts import Conventions, implement_contract

    prompt = implement_contract(Conventions(), defer_pr=defer_pr)
    assert "finite observation deadline" not in prompt
    assert (
        "Finish all local background work" in prompt
        or "poll local background work" in prompt
    )
    if defer_pr:
        assert (
            "CI-only verification runs after the runner creates the approved PR"
            in prompt
        )
    else:
        assert "Do not poll `gh pr checks` or `gh run watch`" in prompt
        assert "Pending remote checks are a successful handoff" in prompt
        assert "verify with `gh pr view`" in prompt
        assert "post-fix local gates are green" in prompt


@pytest.mark.parametrize("defer_pr", [False, True])
def test_implement_contract_bounds_self_review_by_passes_and_deadline(defer_pr):
    # atc#20: an unbounded review → fix → re-review loop spent six passes on
    # test-hardening nits and left 233s for a nine-minute final gate.
    from autop_runner.executor.prompts import Conventions, implement_contract

    prompt = implement_contract(Conventions(), defer_pr=defer_pr)
    assert "until that final diff has no unresolved" not in prompt
    assert "at most three high-effort review passes" in prompt
    assert "only when that pass reported a blocking finding" in prompt
    assert "non-blocking findings as follow-ups in the PR body" in prompt
    assert "`$AUTOP_RUN_DEADLINE`" in prompt
    assert "less than 20 minutes remain, start no new review" in prompt
    assert "no unresolved blocking findings" in prompt


@pytest.mark.parametrize("defer_pr", [False, True])
def test_implement_contract_explains_repo_scoped_token(defer_pr):
    # Spec 079: declared read repositories are available through a narrow
    # token; every other repository remains outside the job's scope.
    from autop_runner.executor.prompts import Conventions, implement_contract

    prompt = implement_contract(Conventions(), defer_pr=defer_pr)
    assert "one PR per repo" not in prompt
    assert "job's repository plus the repositories" in prompt
    assert "listed read repository" in prompt
    assert "should be declared in `read_repos`" in prompt
    assert "`Could not resolve to a Repository`" in prompt
    assert "never request an App installation" in prompt
    assert "repo-local automated follow-up" in prompt
    assert "Do not classify that code work as human-task" in prompt
    assert "Why automation cannot:" in prompt
