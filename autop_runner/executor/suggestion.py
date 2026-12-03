"""`apply_suggestion`, runner side: judge and apply one committable suggestion.

Ported from dispatcher.py @48839d0 `apply_suggestion` (15324), `_judge_suggestion`
(15299) and `_prompt_staging_path_denied` (18233); suggestions.py's
`Suggestion` shape. Split (D37): the plane parses the review comment's
```suggestion block (the webhook payload is the plane's) and ships
`{path, start_line, line, replacement}`; it adds and swaps the reactions
afterwards from `reaction` (phase 4). The runner does what needs the clone:
path containment, the credential-path prompt-staging guard, the stale-anchor
check, the cheap text-only judge in a scratch directory, then a deterministic
edit → commit → push under the repo lock, re-reading the region first.
"""

from __future__ import annotations

import dataclasses
import pathlib
import subprocess
import tempfile
from collections.abc import Mapping
from typing import Any

from autop_runner.config import RunnerConfig
from autop_runner.credentials.broker import TokenBroker
from autop_runner.credentials.env import job_env
from autop_runner.executor import credential_check, gitops, spec_inputs
from autop_runner.executor.flowkit import (
    busy_is_abandon,
    clone_for,
    spec_refusal,
    stage_packet_spec,
)
from autop_runner.executor.routing import FlowRoute, run_flow_agent
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import LeaseSession, Outcome

_PROMPT_STAGING_DENIED_PATH_COMPONENTS = frozenset({".auth"})


@dataclasses.dataclass(frozen=True)
class Suggestion:
    path: str
    start_line: int  # 1-based, inclusive, head-side
    line: int  # 1-based, inclusive, head-side
    replacement: list[str]  # lines to substitute in (empty = deletion)

    @classmethod
    def from_wire(cls, data: Mapping[str, Any]) -> Suggestion:
        return cls(
            path=str(data["path"]),
            start_line=int(data["start_line"]),
            line=int(data["line"]),
            replacement=[str(x) for x in data.get("replacement") or []],
        )


def prompt_staging_path_denied(path: pathlib.PurePath) -> bool:
    """Whether a worktree-relative file must never become LLM prompt input
    (e.g. a Playwright auth-state file under `e2e/.auth/`)."""
    return any(part in _PROMPT_STAGING_DENIED_PATH_COMPONENTS for part in path.parts)


def judge_prompt(s: Suggestion, region: list[str]) -> str:
    return (
        f"A code-review bot proposed replacing lines {s.start_line}-"
        f"{s.line} of `{s.path}` with a suggestion.\n\n"
        "CURRENT CODE (the exact lines to be replaced):\n```\n"
        + "\n".join(region)
        + "\n```\n\n"
        "SUGGESTED REPLACEMENT:\n```\n" + "\n".join(s.replacement) + "\n```\n\n"
        "Apply it ONLY if it is a correct, safe, unambiguous improvement that stands "
        "on its own with no further changes. Reply with `APPLY` or `SKIP` as the first "
        "word, then a one-line reason."
    )


def judge(
    route, settings, s: Suggestion, region: list[str], **kwargs
) -> tuple[bool, str]:
    """Text-only: a scratch directory with no repo access, so it can never
    edit anything; the executor applies the edit itself."""
    with tempfile.TemporaryDirectory(prefix="autop-judge-") as scratch:
        ok, result = run_flow_agent(
            route,
            pathlib.Path(scratch),
            judge_prompt(s, region),
            settings=settings,
            **kwargs,
        )
    text = (result or "").strip()
    return (ok and text.upper().startswith("APPLY")), text[:200]


def _skip(reason: str, **facts: Any) -> Outcome:
    # Nothing was changed: an effect-free, non-retryable end.
    return Outcome("succeeded", {"applied": False, "skipped": reason, **facts})


def make_apply_suggestion_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
):
    @busy_is_abandon
    def execute(session: LeaseSession) -> Outcome:
        _repo, repo_dir, refused = clone_for(config, session)
        if refused is not None:
            return refused
        packet = session.packet
        branch = str(packet["branch"])
        s = Suggestion.from_wire(packet["suggestion"])
        route = FlowRoute.from_wire(packet["route"])
        sink = session.sink()
        with TokenBroker(
            session.client,
            session.job,
            on_stale=session.lose,
            push_refs=f"refs/heads/{branch}",
        ) as broker:
            genv = job_env(broker, base_env)
            blocked = credential_check.preflight(session, repo_dir, genv)
            if blocked is not None:
                return blocked
            wt = gitops.prepare_worktree(repo_dir, branch, create=False, env=genv)
            # Protocol 13: the judge reads only the region, but the worktree
            # keeps the PR's current pin rather than a stale leftover.
            try:
                stage_packet_spec(wt, packet)
            except (spec_inputs.SpecInputError, OSError) as exc:
                return spec_refusal(exc, cap=route.full.max_turns)
            # Contain the path: it comes from an attacker-influenceable review
            # comment, and `wt / path` neutralises neither `..` nor an absolute
            # path. Check the untrusted spelling first: resolving an in-worktree
            # `.auth` symlink would erase the credential-bearing component.
            wt_real = wt.resolve()
            if prompt_staging_path_denied(pathlib.PurePath(s.path)):
                return _skip("credential path excluded from prompt staging")
            try:
                fpath = (wt / s.path).resolve(strict=False)
            except (OSError, ValueError):
                return _skip(f"cannot resolve path {s.path!r}")
            if not fpath.is_relative_to(wt_real):
                return _skip(f"path {s.path!r} escapes the worktree")
            if prompt_staging_path_denied(fpath.relative_to(wt_real)):
                return _skip("credential path excluded from prompt staging")
            if not fpath.exists():
                return _skip(f"{s.path} not found in worktree")
            content = fpath.read_text().split("\n")
            if s.start_line < 1 or s.line > len(content) or s.start_line > s.line:
                return _skip(
                    f"anchor {s.start_line}-{s.line} out of range "
                    f"({len(content)} lines) — stale"
                )
            region = content[s.start_line - 1 : s.line]
            sink.update(last_action="judging suggestion")
            apply, reason = judge(
                route,
                settings,
                s,
                region,
                env=genv,
                sink=sink,
                evidence_key=session.job["job_id"],
                cancel=session.abort,
            )
            if session.abort.is_set():
                return Outcome("abandoned", {"reason": "cancelled"}, effect_free=True)
            if not apply:
                return _skip(reason, reaction="confused")
            # Re-read under the repo lock: another apply on the same file may have
            # committed since the judge saw `region`.
            with gitops.busy(wt), gitops.repo_lock(repo_dir):
                cur = fpath.read_text().split("\n")
                if (
                    s.start_line < 1
                    or s.line > len(cur)
                    or s.start_line > s.line
                    or cur[s.start_line - 1 : s.line] != region
                ):
                    result = subprocess.CompletedProcess([], 1)
                    reason = "region changed since judge (concurrent apply?)"
                else:
                    cur[s.start_line - 1 : s.line] = s.replacement
                    fpath.write_text("\n".join(cur))
                    gitops.sh(["git", "add", s.path], cwd=str(wt), env=genv)
                    commit = gitops.sh(
                        [
                            "git",
                            "commit",
                            "-m",
                            f"fix: apply review suggestion on {s.path}",
                        ],
                        cwd=str(wt),
                        env=genv,
                    )
                    # A failed commit means nothing changed: never push an empty
                    # HEAD or report "applied".
                    result = (
                        gitops.sh(
                            [
                                "git",
                                "push",
                                "origin",
                                f"HEAD:refs/heads/{branch}",
                            ],
                            cwd=str(wt),
                            env=genv,
                        )
                        if commit.returncode == 0
                        else commit
                    )
        ok = result.returncode == 0
        detail = {
            "applied": ok,
            "reason": reason[:120],
            "reaction": "rocket" if ok else "confused",
            "path": s.path,
        }
        return Outcome("succeeded" if ok else "failed", detail)

    return execute
