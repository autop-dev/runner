"""Every flow executor this runner build can run, by job kind.

A kind missing here is abandoned effect-free by the worker (D29), so the plane
routes it to a runner that has it.
"""

from __future__ import annotations

from collections.abc import Mapping

from autop_runner.config import RunnerConfig
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import EXECUTORS, Executor


def build_executors(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Executor]:
    from autop_runner.executor.address_review import make_address_review_executor
    from autop_runner.executor.arbitration import make_review_arbitration_executor
    from autop_runner.executor.audit import make_project_audit_executor
    from autop_runner.executor.authoring import make_authoring_executor
    from autop_runner.executor.comment_interpret import make_comment_interpret_executor
    from autop_runner.executor.epic import make_epic_finalize_executor
    from autop_runner.executor.fixes import (
        make_ci_fix_executor,
        make_conflict_fix_executor,
    )
    from autop_runner.executor.human_followups import (
        make_human_followups_executor,
    )
    from autop_runner.executor.implement import make_implement_executor
    from autop_runner.executor.issue_comment import (
        make_address_issue_comment_executor,
    )
    from autop_runner.executor.issue_mention import make_issue_mention_executor
    from autop_runner.executor.pre_review import make_pre_review_executor
    from autop_runner.executor.prepare import make_prepare_repo_executor
    from autop_runner.executor.reap import make_reap_worktrees_executor
    from autop_runner.executor.retro import make_retro_executor
    from autop_runner.executor.review import make_pr_review_executor
    from autop_runner.executor.setup import make_setup_executor
    from autop_runner.executor.suggestion import make_apply_suggestion_executor

    makers = {
        "implement": make_implement_executor,
        "pr_review": make_pr_review_executor,
        "pre_review": make_pre_review_executor,
        "ci_fix": make_ci_fix_executor,
        "conflict_fix": make_conflict_fix_executor,
        "address_review": make_address_review_executor,
        "apply_suggestion": make_apply_suggestion_executor,
        "address_issue_comment": make_address_issue_comment_executor,
        # Protocol 4 (D86): the plane offers it only to a claim at >= 4.
        "issue_mention": make_issue_mention_executor,
        "epic_finalize": make_epic_finalize_executor,
        "prepare_repo": make_prepare_repo_executor,
        # Protocol 5 (spec 306, D94): the plane offers it only at >= 5.
        "reap_worktrees": make_reap_worktrees_executor,
        # Protocol 19 (control spec 035): offered only at >= 19.
        "project_audit": make_project_audit_executor,
        # Protocol 22 (control spec 045): offered only at >= 22.
        "review_arbitration": make_review_arbitration_executor,
        # Protocol 23 (spec 042): the plane offers it only at >= 23.
        "authoring_turn": make_authoring_executor,
        # Protocol 25 (spec 044): the plane offers it only at >= 25.
        "setup_turn": make_setup_executor,
    }
    return {
        **EXECUTORS,
        **{kind: make(config, settings, base_env) for kind, make in makers.items()},
        # The analyst needs no clone and no GitHub access at all.
        "retro": make_retro_executor(settings, base_env),
        # Protocol 29 (control spec 074): bounded, tool-free intent selection.
        "comment_interpret": make_comment_interpret_executor(settings, base_env),
        # Protocol 16 (spec 023 US3): retro's isolation over the plane's bundle.
        "epic_human_followups": make_human_followups_executor(settings, base_env),
    }
