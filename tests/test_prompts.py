"""Declared-gate prompt contracts."""

import hashlib

from autop_runner.executor import gatedecl, rubric
from autop_runner.executor import implement_pre_review as local_review
from autop_runner.executor.gatedecl import Declaration, Gate
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import (
    CODING_CONTRACT,
    Conventions,
    declared_gates_block,
    implement_contract,
    with_contract,
)
from tests import test_implement as implement_tests
from tests import test_implement_pre_review as pre_review_tests
from tests import test_issue_mention as issue_mention_tests
from tests import test_pr_flows as pr_flow_tests

# The prompt every flow gets when the base branch declares no gates. The
# baseline moves only with an intentional prompt change; R043 (2026-11-05)
# moved every CODING_CONTRACT-bearing flow for the "stand-in for that step"
# clarification and `ci_fix` again for SUITE_REPAIR_SCOPE and
# CI_VERIFIES_UNRUNNABLE_GATE. Spec 067 US4 moved visual verification into the
# human part of the PR description. Spec 067 US5 changed the release PR shape
# in `epic_finalize`, which carries no CODING_CONTRACT. Runner #270 keeps
# per-issue Feature Designs in PR evidence rather than tracked files.
LEGACY_PROMPT_SHA256 = {
    "implement": "334a88a0b223ed33f60126468a326d4b56df2d10b8287dfb9cf14791182e121d",
    "pre_review_repair": "cc4e9286ebff1ae3da93917365586692dbcbcebebe1b435a4099d944966738ec",
    "ci_fix": "dfc1df09fe566b85b32ef05fd71440f922bef82fccfef305c1b512e178b3b6cd",
    "conflict_fix": "ac467e63564758268af87291accbcea200bcc10c33a693b2f57faab7df5bc129",
    "issue_mention": "7e5a630e917ab9a0377359bb5a1ee05ccbe383dbce94958d9a68d9444cd11799",
    "address_review": "0e65743b8cbc2bf0a4d44f29972ef7f9b8d6d09fbede16ffdc386a639c194231",
    "epic_finalize": "0d474cc8b13e9b018ac73a20ec4ec450f0673ed99bdfd421487701ebc468d6db",
}


def declaration():
    return Declaration(
        (
            Gate(
                "lint", "echo `git rev-parse HEAD` && ruff check .", "local", None, None
            ),
            Gate("unit", "pytest -v", "local", None, None),
            Gate(
                "functions", "pytest fns", "ci", "Functions `tests`", "needs `docker`"
            ),
        )
    )


def test_declared_block_renders_local_and_ci_gates_verbatim_per_contract():
    block = declared_gates_block(declaration(), "epic/059")
    assert "- lint: ``echo `git rev-parse HEAD` && ruff check .``" in block
    assert "- unit: `pytest -v`" in block
    assert (
        "- functions — CI check `` Functions `tests` `` (`` needs `docker` ``)" in block
    )


def test_local_gate_that_cannot_run_is_a_stop():
    block = declared_gates_block(declaration(), "main")
    assert "stop and explain, naming the gate: it is declared\nlocal" in block
    assert "never stop because of\nthem" in block
    assert "Gates not run locally" in block
    assert "inside the PR description's evidence block" in block


def test_an_unbuilt_project_environment_is_set_up_not_a_stop():
    """Spec 073: a fresh checkout's missing `.venv` is setup, not a missing
    tool (atc#340's revise stopped twice on `.venv/bin/ruff`)."""
    block = declared_gates_block(declaration(), "main")
    setup = block.index("is not a missing tool: create it first")
    assert "`.venv/`, `node_modules/`" in block
    assert "repository's documented setup command" in block
    assert setup < block.index("stop and explain, naming the gate")


def test_prompt_helpers_default_to_the_legacy_contract():
    conventions = Conventions()
    assert with_contract("task", "") == "task\n\n" + CODING_CONTRACT
    assert "Then run all full gates once" in implement_contract(conventions)
    assert "Run the declared gates below" not in implement_contract(conventions)


def test_declared_contracts_replace_only_full_gate_sentences():
    decl = declaration()
    assert "Run the declared gates below once" in with_contract(
        "task", "", declared=decl
    )
    assert "Then run the declared gates below once" in implement_contract(
        Conventions(), declared=decl
    )


def test_implement_contract_describes_the_short_pr_shape():
    prompt = implement_contract(Conventions())

    assert "2\u20135 sentences or bullets" in prompt
    assert "`## Verify`" in prompt and "optional `## Notes`" in prompt
    assert "2,048" in prompt
    assert "<details><summary>Autop evidence</summary>" in prompt
    assert prompt.count(rubric.COMPLIANCE_OPEN) == 1
    assert prompt.count(rubric.COMPLIANCE_CLOSE) == 1
    assert "`### Self-review`" in prompt and "`### Gates`" in prompt
    assert "self-review evidence:" not in prompt
    assert prompt.index("<details><summary>Autop evidence</summary>") < prompt.index(
        "`### Self-review`"
    )


def test_a_following_pre_review_replaces_the_coders_dedicated_review():
    """Control C101: one dedicated code review per draft, the pre-review's."""
    full = implement_contract(Conventions())
    lean = implement_contract(Conventions(), pre_review_follows=True)

    assert "use `/code-review high`" in full
    assert "do not run `/code-review`" in lean
    assert "`/code-review high`" not in lean
    assert "at most three high-effort review passes" not in lean
    # What the pre-review cannot replace stays: the coder's own full-diff
    # read, the compliance table, the deadline, the gates and the evidence.
    for kept in (
        "perform a fresh full-diff review",
        "FIRST produce the spec-compliance table",
        "fix every MISSING before continuing",
        "`$AUTOP_RUN_DEADLINE`",
        "cut short that review pass. Then run all full gates once",
        "post-fix local gates are green",
        "`### Self-review`",
    ):
        assert kept in lean, kept
    assert "Then run the declared gates below once" in implement_contract(
        Conventions(), declared=declaration(), pre_review_follows=True
    )


def test_implement_contract_keeps_per_issue_feature_design_out_of_the_tree():
    prompt = implement_contract(Conventions())

    assert "do not write a second Feature Design" in prompt
    assert "Only when the issue has NO `Spec:` line" in prompt
    assert "carry it in the pull-request body" in prompt
    assert "preferably the job's evidence block" in prompt
    assert "never in a tracked file" in prompt
    assert "`DECISIONS.md` entries remain allowed" in prompt


def _fixture(factory, root, monkeypatch):
    root.mkdir(exist_ok=True)
    # The caller has already activated fixture_file_transport.
    return factory.__wrapped__(root, monkeypatch, fixture_file_transport=None)


def _all_gate_flow_prompts(root, monkeypatch, *, invalid):
    root.mkdir(exist_ok=True)
    with monkeypatch.context() as patch:
        if invalid:
            patch.setattr(
                gatedecl,
                "load",
                lambda *args: (
                    None,
                    {"gates_declaration": "invalid: gate[1].needs: unknown key"},
                ),
            )

        implement_world = _fixture(implement_tests.world, root / "implement", patch)
        implement_world.run("login_refused")
        prompts = {
            "implement": (implement_world.logs / "prompt.txt").read_text(),
        }

        pre_review_world = _fixture(implement_tests.world, root / "pre-review", patch)
        pre_review_world = pre_review_tests.implementation.__wrapped__(
            pre_review_world, patch
        )
        repair_prompts = []

        def capture_repair(route, wt, prompt, **kwargs):
            repair_prompts.append(prompt)
            return RunOutcome(True, "fixed")

        def one_repair(snapshot, review, repair, **kwargs):
            repair(pre_review_tests.BLOCKER)
            return local_review.Approval(reason="baseline captured")

        patch.setattr(local_review, "run_flow_agent", capture_repair)
        patch.setattr(local_review, "gate", one_repair)
        pre_review_world.run(
            "commit_only",
            pre_review={
                "route": {
                    "flow": "pre_review",
                    "full": {"provider": "claude", "model": "sonnet"},
                    "timeout_seconds": 5,
                }
            },
        )
        prompts["pre_review_repair"] = repair_prompts[0]

        pr_world = _fixture(pr_flow_tests.world, root / "pr-flows", patch)
        for kind, packet in (
            ("ci_fix", {"pr": 12, "branch": pr_flow_tests.BRANCH}),
            (
                "conflict_fix",
                {"pr": 12, "branch": pr_flow_tests.BRANCH, "conventions": {}},
            ),
            (
                "address_review",
                {
                    "pr": 12,
                    "branch": pr_flow_tests.BRANCH,
                    "feedback": "- [BLOCKING] a.py:1 — bug (spec: FR-001)",
                    "state": "CHANGES_REQUESTED",
                    "source": "bot",
                    "conventions": {},
                    "bots": {"coder": "autop-coder[bot]"},
                },
            ),
        ):
            result = pr_world.run(kind, "fail", **packet)
            prompts[kind] = result.prompts[-1]

        branch = pr_flow_tests._epic_branch(pr_world)
        patch.setattr(pr_flow_tests.publication, "pr_for_branch", lambda *a, **k: 77)
        result = pr_world.run(
            "epic_finalize", "push", issue=5, branch=branch, conventions={}
        )
        prompts["epic_finalize"] = result.prompts[-1]

        mention_world = _fixture(
            issue_mention_tests.world, root / "issue-mention", patch
        )
        prompts["issue_mention"] = mention_world.run("reply").prompts[0]
        return prompts


def test_absent_or_invalid_declaration_prompts_unchanged(
    tmp_path, monkeypatch, fixture_file_transport
):
    absent = _all_gate_flow_prompts(tmp_path / "absent", monkeypatch, invalid=False)
    invalid = _all_gate_flow_prompts(tmp_path / "invalid", monkeypatch, invalid=True)

    assert invalid == absent
    assert {
        flow: hashlib.sha256(prompt.encode()).hexdigest()
        for flow, prompt in absent.items()
    } == LEGACY_PROMPT_SHA256
