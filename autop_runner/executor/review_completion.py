"""address_review completion: two observable effects, and one resumed turn.

Ported from dispatcher.py @829afa7 (the end state of the chain ae8fb3d #431
→ 2e83b2d #438 → 2b3bc73 #508 → 66ffb7a #501, confirmed by 829afa7 #519):
`_address_review_comment_id`, `_review_thread_completion_snapshot`,
`_review_no_change_marker`, `_ReviewCompletionEffect`,
`_review_completion_error`, the `completion_contract` prompt text of
`address_review`, `_address_review_completion_continuation_instruction`,
`_address_review_continuation_config` and
`_address_review_completion_continuation`.

A clean runtime exit is only a runtime fact. A round is complete when GitHub
shows exactly one of:

(a) the remote PR head moved to the agent's exact commit — no reply needed;
(b) the head is unchanged, the worktree still sits at its hand-off HEAD, and a
    NEW reply by the coder carries the loop marker, the completion marker, the
    trigger marker and a strict `NO_CHANGE:` / non-empty `reason:`
    declaration, in the PR conversation or as an inline review-thread reply
    (paginated REST read). The trigger marker names the comment that started
    the round, or — for a formal review body, which has no comment id — the
    review (`trigger-review-id=`, spec 301 / D94, core 7e4261d on the unmerged
    `feat/issue-473`; 66ffb7a had exempted review rounds from any binding). A
    comment id wins when both are present; a round with neither is exempt.

The legacy all-DECLINED table on an untouched worktree is still accepted while
older prompts drain, as in the core. The core's intermediate terminal-string
contract (`resolution: replied_no_change` / `reply_comment_id:`) is not
ported: 2b3bc73 removed it from the prompt and 66ffb7a made the GitHub reply
authoritative over any terminal prose; the core kept it only to word one
continuation instruction.

Autop adaptations: the coder's login and markers come from the packet (D35);
the no-change marker is Autop-named (D19); the verified reply id goes back to
the plane in the report (`completion`), which records it for redelivery
suppression in its settle transaction (the core wrote a local JSON file).
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
import threading
from collections.abc import Mapping
from typing import Any

from autop_runner.executor import ci_verdict, gitops, publication, rubric
from autop_runner.executor import review_worktree as rw
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.prompts import Conventions
from autop_runner.executor.review_diff import pr_head_sha
from autop_runner.executor.routing import AgentConfig, FlowRoute, reclassified
from autop_runner.executor.runtime import resume_session_args, run_agent
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.forge import calls as forge
from autop_runner.redact import redact_text

# The trusted reply's binding to the exact PR comment — or formal review —
# that started the round. The ids are plane-owned (webhook) and validated
# before they reach the marker. The two kinds are separately named so equal
# raw ids can never satisfy each other (spec 301, core 7e4261d).
REVIEW_NO_CHANGE_MARKER = "<!-- autop-review-no-change trigger-comment-id={id} -->"
REVIEW_NO_CHANGE_REVIEW_MARKER = (
    "<!-- autop-review-no-change trigger-review-id={id} -->"
)

COULD_NOT_QUERY = "could not query PR completion evidence"
NO_REPLY = "no new review-completion PR reply"
NO_PUSH = "no pushed PR head change"
REPLY_FILE = ".autop/reply.md"

CONTINUATION_TURNS = 1
_SESSION_RE = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
_COMMENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,255}")


def comment_id(value: Any) -> str:
    """One safe GitHub comment identity, or "" (REST ids are integers,
    GraphQL ids opaque; a compact alphabet keeps malformed data out of the
    marker and the plane's record)."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return ""
    text = str(value)
    return text if _COMMENT_ID_RE.fullmatch(text) else ""


def trigger_identity(trigger_comment_id: Any, review_id: Any = None) -> str:
    """`comment:<id>` or `review:<id>`, or "" (core 7e4261d
    `_address_review_trigger_identity`). The comment is the authority when
    both are present: it is what actually invoked the coder."""
    if trigger_comment_id is not None:
        event_id = comment_id(trigger_comment_id)
        return f"comment:{event_id}" if event_id else ""
    event_id = comment_id(review_id)
    return f"review:{event_id}" if event_id else ""


def no_change_marker(trigger_comment_id: Any, review_id: Any = None) -> str:
    """The exact trusted-reply anchor for the round's trigger, if it has one."""
    kind, _, event_id = trigger_identity(trigger_comment_id, review_id).partition(":")
    if kind == "comment":
        return REVIEW_NO_CHANGE_MARKER.format(id=event_id)
    if kind == "review":
        return REVIEW_NO_CHANGE_REVIEW_MARKER.format(id=event_id)
    return ""


def no_change_opening(
    c: Conventions, trigger_comment_id: Any, review_id: Any
) -> list[str]:
    anchor = no_change_marker(trigger_comment_id, review_id)
    return [c.marker, c.review_complete, *([anchor] if anchor else ()), "NO_CHANGE:"]


def completion_contract(
    branch: str,
    trigger_comment_id: Any,
    c: Conventions,
    *,
    review_id: Any = None,
    solo: bool = False,
) -> str:
    """The prompt's two alternatives (2b3bc73): push, or post a marked
    explanation. Shared by the first run and the one resumed turn."""
    opening = "\n".join(no_change_opening(c, trigger_comment_id, review_id))
    reply = (
        f"write `{REPLY_FILE}` for the runner to post, without committing it, with exactly "
        if solo
        else "post a PR conversation comment or inline review-thread reply with exactly "
    )
    return (
        "Required terminal outcome — do not finish until exactly one is true: "
        f"(1) code changed: commit and push it to `{branch}`; or (2) no "
        "code change is needed: leave the worktree at its handed-over HEAD and "
        f"{reply}these opening lines:\n{opening}\n"
        "reason: one concise explanation of why no change is needed. "
        "Free prose, an empty reason, or an unmarked reply is not completion. "
        "If a gate rebuilds a committed binary that is not part of the intended "
        "fix, restore it with `git checkout -- <path>` before finishing; never "
        "leave incidental generated output as a tracked modification. "
    )


def clear_solo_reply(wt: pathlib.Path) -> bool:
    return ci_verdict.clear(wt, REPLY_FILE)


def post_solo_reply(wt, repo, pr, env, head, opening, *, cancelled) -> None:
    """Consume one fresh scratch reply and let the snapshot verify the write."""
    if cancelled() or ci_verdict.tracked(wt, REPLY_FILE):
        return
    try:
        body = ci_verdict._load(wt, REPLY_FILE)
    except (OSError, UnicodeError):
        return
    if not clear_solo_reply(wt) or not body or "\0" in body:
        return
    body = redact_text(body, max_len=len(body))
    lines = body.splitlines()
    if len(lines) <= len(opening) or lines[: len(opening)] != opening:
        return
    reason = lines[len(opening)]
    if not reason.startswith("reason:") or not reason.removeprefix("reason:").strip():
        return
    if pr_head_sha(repo, pr, env=env) == head and not cancelled():
        forge.comment_pr(repo, pr, body, env=env)


def thread_reply_snapshot(
    repo: str, pr: int, *, env: dict, coder_bot: str = rw.CODER_BOT
) -> dict[str, str] | None:
    """Every inline review-comment reply by the coder (REST id → body).

    `gh pr view --comments` only shows the conversation. The paginated
    pull-review-comment endpoint gives the no-change contract the same
    freshness proof on the inline surface. A malformed or incomplete response
    is not evidence (None): a conversation reply can still complete the
    round, an inline one is never inferred from an unavailable read.
    """
    try:
        result = forge.pr_review_comments(repo, pr, env=env)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    try:
        pages = json.loads(result.stdout or "[]")
    except (TypeError, ValueError):
        return None
    if not isinstance(pages, list):
        return None
    if pages and all(isinstance(page, list) for page in pages):
        comments = [comment for page in pages for comment in page]
    elif all(isinstance(comment, dict) for comment in pages):
        comments = pages  # an older gh without --slurp pages returns one list
    else:
        return None
    coder = rw.login_key(coder_bot)
    replies: dict[str, str] = {}
    for comment in comments:
        if not isinstance(comment, dict):
            return None
        cid = comment_id(comment.get("id"))
        user = comment.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        body = comment.get("body")
        if not cid or not isinstance(login, str) or not isinstance(body, str):
            return None
        if rw.login_key(login) == coder:
            if cid in replies:
                return None
            replies[cid] = body
    return replies


@dataclasses.dataclass(frozen=True)
class CompletionEffect:
    """The verified effect of one completion check: `pushed`, or `reply`
    with the GitHub id of the trusted no-change reply."""

    kind: str
    reply_id: str = ""


def completion_error(
    repo: str,
    pr: int,
    expected_agent_head: str,
    before: tuple[str, dict[str, str]] | None,
    *,
    env: dict,
    agent_baseline: str = "",
    forwarded_feedback: str = "",
    trigger_comment_id: Any = None,
    review_id: Any = None,
    thread_before: Mapping[str, str] | None = None,
    effects: list[CompletionEffect] | None = None,
    coder_bot: str = rw.CODER_BOT,
    conventions: Conventions = rw.DEFAULT_CONVENTIONS,
) -> str | None:
    """None when one completion effect is observed, else the missing effect.

    `before` is `rw.coder_reply_snapshot` taken before the run (all coder
    reply ids, so an old reply edited to add the markers is not new);
    `thread_before` the inline snapshot, or None when it was unreadable (then
    only the conversation counts). `effects` receives what was verified.
    """
    effects = effects if effects is not None else []
    after = rw.coder_reply_snapshot(repo, pr, env=env, coder_bot=coder_bot)
    if before is None or after is None:
        return COULD_NOT_QUERY
    head, bodies = after
    if head != before[0]:
        if head != expected_agent_head:
            return (
                f"remote PR head {head!r} does not match agent HEAD "
                f"{expected_agent_head!r}"
            )
        effects.append(CompletionEffect("pushed"))
        return None
    new_replies = [
        (cid, body)
        for cid, body in bodies.items()
        if cid not in before[1] and rw.is_completion_reply(body, conventions)
    ]
    thread_replies: list[tuple[str, str]] = []
    if thread_before is not None:
        thread_after = thread_reply_snapshot(repo, pr, env=env, coder_bot=coder_bot)
        if thread_after is not None:
            thread_replies = [
                (cid, body)
                for cid, body in thread_after.items()
                if cid not in thread_before
                and rw.is_completion_reply(body, conventions)
            ]
    if not new_replies and not thread_replies:
        return NO_REPLY
    untouched = expected_agent_head == (agent_baseline or before[0])
    anchor = no_change_marker(trigger_comment_id, review_id)
    for reply_id, reply in [*new_replies, *thread_replies]:
        if (
            untouched
            and (not anchor or anchor in reply.splitlines())
            and rubric.address_review_no_change_reason(reply) is not None
        ):
            effects.append(CompletionEffect("reply", comment_id(reply_id)))
            return None
    # The @48839d0 all-DECLINED table on an untouched worktree, while rounds
    # started under the older prompt drain (kept by the core at 829afa7):
    # every forwarded finding needs an explicit DECLINED row.
    findings = rubric.finding_texts(forwarded_feedback)
    if not findings and forwarded_feedback.strip():
        findings = [forwarded_feedback.strip()]
    if (
        untouched
        and all(rubric.completion_claims_fix(body) is False for _, body in new_replies)
        and any(
            rubric.completion_declines_all(body, findings) for _, body in new_replies
        )
    ):
        return None
    return NO_PUSH


# ── the one resumed turn (66ffb7a, #501) ──────────────────────────────────────


def continuation_instruction(
    error: str | None, *, unchanged_head: bool, solo: bool = False
) -> str:
    """Name one known missing effect without echoing agent prose; "" for a
    miss the resumed turn cannot fix (an unreadable snapshot, a divergent
    head), which stays on the ordinary charged path."""
    if solo and error in {NO_PUSH, NO_REPLY}:
        return (
            f"Finish by pushing the fix or writing the marked reply to `{REPLY_FILE}`."
        )
    if error == NO_PUSH:
        return (
            "The receiver did not observe a pushed PR head. If you made a fix, commit "
            "and push it now; if no code change is needed, post the strict marked "
            "NO_CHANGE reply with its reason now."
        )
    if error == NO_REPLY:
        if unchanged_head:
            return (
                "The receiver did not observe a pushed PR head or a marked completion "
                "reply. If you made a fix, commit and push it now; if no code change is "
                "needed, post the strict marked NO_CHANGE reply with its reason now."
            )
        return (
            "The receiver observed the PR-head change but no marked completion reply. "
            "Post the required marked completion reply now; do not claim NO_CHANGE for "
            "the already-pushed fix."
        )
    return ""


def continuation_config(
    route: FlowRoute, attempts: list, final: Mapping[str, Any]
) -> AgentConfig | None:
    """Re-resolve the complete config that produced the resumable session
    (`_address_review_continuation_config`): the last provider attempt's
    profile (else its tier), agreeing with the recorded runtime, backend and
    model and with the final provider the run reported. None fails closed."""
    if not attempts or not isinstance(attempts[-1], dict):
        return None
    attempt = attempts[-1]
    profile = attempt.get("profile")
    if isinstance(profile, str) and profile:
        candidates = [
            route.full,
            *([route.cheap] if route.cheap else ()),
            *route.fallbacks,
        ]
        selected = next((cfg for cfg in candidates if cfg.profile == profile), None)
    elif attempt.get("tier") == "cheap":
        selected = route.cheap
    else:
        selected = route.full
    if selected is None:
        return None
    recorded = (
        attempt.get("runtime"),
        attempt.get("backend") or "",
        attempt.get("model") or "",
    )
    chosen = (selected.provider, selected.backend, selected.model or "")
    last = (final.get("final_provider"), final.get("final_backend") or "")
    if chosen != recorded or chosen[:2] != last:
        return None
    return selected


def continuation_prompt(instruction: str, contract: str) -> str:
    return (
        "Your address-review run exited cleanly, but the receiver did not observe "
        "a required completion effect. This is ONE final continuation turn in the "
        "same session. Do not start unrelated work, make a new plan, or leave a gate "
        "running. Correct only the missing effect now.\n\n"
        + instruction
        + "\n\n"
        + contract
    )


def resume_continuation(
    cfg: AgentConfig | None,
    session_id: Any,
    wt: pathlib.Path,
    prompt: str,
    *,
    repo: str,
    pr: int,
    branch: str,
    settings: RuntimeSettings,
    env: dict,
    sink=None,
    evidence_key: str | None = None,
    cancel: threading.Event | None = None,
) -> RunOutcome | None:
    """Resume the clean Claude session for exactly one turn, or None.

    A new session is not a continuation: it can lose the agent's completed
    reasoning and repeat mutation. Only Claude has the `--resume` contract
    (`runtime.resume_session_args`), so every other route — and a missing or
    malformed session id — declines, and the caller hands off instead.
    """
    if (
        cfg is None
        or cfg.provider != "claude"
        or not isinstance(session_id, str)
        or not _SESSION_RE.fullmatch(session_id)
    ):
        return None
    start_sha = gitops.head_sha(wt, env=env)
    outcome = run_agent(
        wt,
        prompt,
        settings=settings,
        max_turns=CONTINUATION_TURNS,
        model=cfg.model,
        provider=cfg.provider,
        backend=cfg.backend,
        thinking_tokens=cfg.thinking_tokens,
        effort=cfg.effort,
        extra_args=resume_session_args(list(cfg.extra_args), session_id),
        env=env,
        sink=sink,
        evidence_key=evidence_key,
        cancel=cancel,
        publish_guard=True,
        pushed_sha_resolver=lambda: rw.verified_pushed_pr_sha(repo, pr, wt, env=env),
        publication_verifier=lambda: publication.verified_pushed_branch_sha(
            repo, branch, wt, pre_run_sha=start_sha, env=env
        ),
        flow="address_review",
    )
    return reclassified(outcome, cfg.provider)  # spec 029: a refused login
