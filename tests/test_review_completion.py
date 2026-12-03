"""address_review completion effects and the one resumed turn, as units.

Ported from example-org/autopilot-core@829afa7 tests/test_dispatcher.py:
`test_review_completion_*`, `test_review_thread_completion_snapshot_*`,
`test_address_review_completion_continuation_uses_recorded_claude_route`
(ae8fb3d #431, 2e83b2d #438, 2b3bc73 #508, 66ffb7a #501), with Autop's
markers and the coder login from the packet. The terminal-string
(`replied_no_change`) cases are not ported: that contract is not.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from autop_runner.executor import review_completion as rc
from autop_runner.executor import review_worktree as rw
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.routing import FlowRoute

MARKER = "<!-- autop -->"
DONE = "<!-- autop-review-complete -->"
ANCHOR = "<!-- autop-review-no-change trigger-comment-id=123 -->"
NO_CHANGE = f"{MARKER}\n{DONE}\n{ANCHOR}\nNO_CHANGE:\nreason: already present."


def _cp(stdout="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, "")


def _after(monkeypatch, head, bodies, threads=None):
    monkeypatch.setattr(rw, "coder_reply_snapshot", lambda *a, **k: (head, bodies))
    monkeypatch.setattr(rc, "thread_reply_snapshot", lambda *a, **k: threads)


def error(before, head="old", **kw):
    return rc.completion_error("o/r", 7, head, before, env={}, **kw)


# ── snapshots ────────────────────────────────────────────────────────────────


def test_the_snapshot_keeps_every_trusted_coder_body(monkeypatch):
    """ae8fb3d: non-completion replies are freshness evidence too."""
    body = f"{MARKER}\n{DONE}\n| finding | FIXED | DECLINED(reason) |"
    payload = {
        "headRefOid": "h",
        "comments": [
            {"id": "9", "body": body, "author": {"login": "autop-coder"}},
            {"id": "10", "body": "hi", "author": {"login": "autop-coder"}},
            {"id": "11", "body": body, "author": {"login": "mallory"}},
        ],
    }
    monkeypatch.setattr(rw.gitops, "sh", lambda *a, **k: _cp(json.dumps(payload)))
    assert rw.coder_reply_snapshot("o/r", 7, env={}) == ("h", {"9": body, "10": "hi"})
    # The pre-review decline proof still reads only the marked replies.
    assert rw.review_completion_snapshot("o/r", 7, env={}) == ("h", {"9": body})


def test_an_unreadable_snapshot_is_none(monkeypatch):
    monkeypatch.setattr(rw.gitops, "sh", lambda *a, **k: _cp("", 1))
    assert rw.coder_reply_snapshot("o/r", 7, env={}) is None


def test_the_thread_snapshot_collects_trusted_inline_replies(monkeypatch):
    payload = [
        [{"id": 11, "body": "untrusted marker", "user": {"login": "participant"}}],
        [{"id": 42, "body": "trusted", "user": {"login": "autop-coder[bot]"}}],
    ]
    calls = []
    monkeypatch.setattr(
        rc.gitops,
        "sh",
        lambda args, **kw: calls.append(args) or _cp(json.dumps(payload)),
    )
    assert rc.thread_reply_snapshot("o/r", 7, env={}) == {"42": "trusted"}
    assert calls == [
        [
            "gh",
            "api",
            "repos/o/r/pulls/7/comments?per_page=100",
            "--paginate",
            "--slurp",
        ]
    ]


@pytest.mark.parametrize(
    "stdout, rc_",
    [
        ("", 1),
        ("{not json", 0),
        (json.dumps({"id": 1}), 0),
        (json.dumps([[{"id": 1, "user": {"login": "x"}}]]), 0),  # no body
        (json.dumps([[{"id": True, "body": "b", "user": {"login": "x"}}]]), 0),
        (
            json.dumps(
                [
                    [{"id": 4, "body": "a", "user": {"login": "autop-coder[bot]"}}],
                    [{"id": 4, "body": "b", "user": {"login": "autop-coder[bot]"}}],
                ]
            ),
            0,
        ),
    ],
)
def test_a_malformed_thread_read_is_not_evidence(monkeypatch, stdout, rc_):
    monkeypatch.setattr(rc.gitops, "sh", lambda *a, **k: _cp(stdout, rc_))
    assert rc.thread_reply_snapshot("o/r", 7, env={}) is None


def test_a_flat_page_from_an_older_gh_is_accepted(monkeypatch):
    flat = [{"id": 5, "body": "b", "user": {"login": "autop-coder[bot]"}}]
    monkeypatch.setattr(rc.gitops, "sh", lambda *a, **k: _cp(json.dumps(flat)))
    assert rc.thread_reply_snapshot("o/r", 7, env={}) == {"5": "b"}


# ── the two effects (2b3bc73) ────────────────────────────────────────────────


def test_an_exact_pushed_head_completes_without_a_reply(monkeypatch):
    _after(monkeypatch, "agent-head", {})
    effects = []
    assert error(("old", {}), "agent-head", effects=effects) is None
    assert effects == [rc.CompletionEffect("pushed")]


def test_a_moved_head_that_is_not_the_agents_fails(monkeypatch):
    _after(monkeypatch, "unrelated", {"2": f"{MARKER}\nBlocked pending input"})
    assert error(("old", {}), "agent-head") == (
        "remote PR head 'unrelated' does not match agent HEAD 'agent-head'"
    )


def test_neither_effect_is_completion_missing(monkeypatch):
    _after(monkeypatch, "old", {})
    assert error(("old", {})) == rc.NO_REPLY


def test_a_fresh_marked_no_change_reply_completes_and_names_its_id(monkeypatch):
    _after(monkeypatch, "old", {"1": "earlier", "IC_2": NO_CHANGE})
    effects = []
    assert (
        error(("old", {"1": "earlier"}), trigger_comment_id=123, effects=effects)
        is None
    )
    assert effects == [rc.CompletionEffect("reply", "IC_2")]


def test_a_round_with_no_trigger_identity_is_exempt_from_the_anchor(monkeypatch):
    """66ffb7a: without any trigger id there is nothing to bind; the rest is
    strict. Every plane packet names a comment or a review, so this is only
    the defensive fallback now (spec 301)."""
    reply = f"{MARKER}\n{DONE}\nNO_CHANGE:\nreason: already addressed."
    _after(monkeypatch, "old", {"2": reply})
    assert error(("old", {})) is None


REVIEW_ANCHOR = "<!-- autop-review-no-change trigger-review-id=5317844699 -->"
REVIEW_NO_CHANGE = NO_CHANGE.replace(ANCHOR, REVIEW_ANCHOR)


def test_a_review_body_round_completes_with_a_review_bound_reply(monkeypatch):
    """Spec 301 (core 7e4261d): a formal review has no comment id, so the
    reply binds to the review id instead, and its id is reported."""
    _after(monkeypatch, "old", {"1": "earlier", "IC_2": REVIEW_NO_CHANGE})
    effects = []
    assert (
        error(("old", {"1": "earlier"}), review_id=5317844699, effects=effects) is None
    )
    assert effects == [rc.CompletionEffect("reply", "IC_2")]


@pytest.mark.parametrize(
    "reply",
    [
        # No anchor at all: the review round is no longer exempt.
        f"{MARKER}\n{DONE}\nNO_CHANGE:\nreason: already addressed.",
        # Another review's anchor.
        REVIEW_NO_CHANGE.replace("5317844699", "5317844700"),
        # A comment anchor with the same raw id cannot stand in for a review.
        NO_CHANGE.replace("=123", "=5317844699"),
        # Marked but no reason.
        REVIEW_NO_CHANGE.replace("reason: already present.", "reason: "),
    ],
)
def test_a_review_body_round_rejects_an_unbound_or_invalid_reply(monkeypatch, reply):
    _after(monkeypatch, "old", {"IC_2": reply})
    assert error(("old", {}), review_id=5317844699) == rc.NO_PUSH


def test_a_review_body_reply_must_be_new_and_on_an_untouched_worktree(monkeypatch):
    """D79's freshness rule holds for the review anchor too."""
    _after(monkeypatch, "old", {"IC_2": REVIEW_NO_CHANGE})
    assert error(("old", {"IC_2": "older"}), review_id=5317844699) == rc.NO_REPLY
    assert error(("old", {}), "local-commit", review_id=5317844699) == rc.NO_PUSH


def test_a_review_marker_cannot_complete_a_comment_triggered_round(monkeypatch):
    """The comment stays the authority when both ids are present (7e4261d)."""
    _after(monkeypatch, "old", {"IC_2": REVIEW_NO_CHANGE})
    assert (
        error(("old", {}), trigger_comment_id=123, review_id=5317844699) == rc.NO_PUSH
    )


def test_the_review_marker_is_validated_and_namespaced():
    assert rc.no_change_marker(None, 5317844699) == REVIEW_ANCHOR
    assert rc.no_change_marker(123, 5317844699) == ANCHOR
    assert rc.no_change_marker(None, "12;rm") == ""
    assert rc.no_change_marker(None, True) == ""
    assert rc.trigger_identity(None, 7) == "review:7"
    assert rc.trigger_identity(7, None) == "comment:7"
    assert rc.trigger_identity(None, None) == ""


def test_a_fresh_inline_no_change_reply_completes(monkeypatch):
    _after(monkeypatch, "old", {"IC_earlier": "earlier"}, threads={"42": NO_CHANGE})
    effects = []
    assert (
        error(
            ("old", {"IC_earlier": "earlier"}),
            trigger_comment_id=123,
            thread_before={},
            effects=effects,
        )
        is None
    )
    assert effects == [rc.CompletionEffect("reply", "42")]


def test_an_old_inline_reply_or_an_unread_inline_baseline_does_not_count(
    monkeypatch,
):
    _after(monkeypatch, "old", {}, threads={"42": NO_CHANGE})
    assert error(("old", {}), trigger_comment_id=123, thread_before={"42": "x"}) == (
        rc.NO_REPLY
    )
    assert error(("old", {}), trigger_comment_id=123, thread_before=None) == rc.NO_REPLY


def test_a_reply_anchored_to_another_trigger_is_not_completion(monkeypatch):
    other = NO_CHANGE.replace("=123", "=999")
    _after(monkeypatch, "old", {"IC_2": other})
    assert error(("old", {}), trigger_comment_id=123) == rc.NO_PUSH


def test_a_preexisting_reply_edited_to_add_markers_is_not_new(monkeypatch):
    _after(monkeypatch, "old", {"IC_2": NO_CHANGE})
    assert (
        error(("old", {"IC_2": "An older status comment."}), trigger_comment_id=123)
        == rc.NO_REPLY
    )


@pytest.mark.parametrize(
    "reply",
    [
        f"{MARKER}\n{DONE}\nNO_CHANGE:\nreason: ",
        f"{MARKER}\n{DONE}\nno change needed",
        f"{MARKER}\n{DONE}\n```\nNO_CHANGE:\nreason: fenced\n```",
    ],
)
def test_an_invalid_no_change_declaration_is_not_completion(monkeypatch, reply):
    _after(monkeypatch, "old", {"2": reply})
    assert error(("old", {})) == rc.NO_PUSH


def test_an_unmarked_or_untrusted_no_change_reply_is_not_completion(monkeypatch):
    unmarked = f"{MARKER}\nNO_CHANGE:\nreason: a completion marker is required"
    _after(monkeypatch, "old", {"2": unmarked})
    assert error(("old", {})) == rc.NO_REPLY
    payload = {
        "headRefOid": "old",
        "comments": [{"id": "2", "body": NO_CHANGE, "author": {"login": "untrusted"}}],
    }
    monkeypatch.setattr(rw, "coder_reply_snapshot", rw.coder_reply_snapshot)
    monkeypatch.setattr(rw.gitops, "sh", lambda *a, **k: _cp(json.dumps(payload)))
    assert rc.completion_error("o/r", 7, "old", ("old", {}), env={}) == rc.NO_REPLY


def test_a_no_change_reply_on_a_moved_worktree_is_not_completion(monkeypatch):
    """The agent committed and did not push: the reply does not cover it."""
    _after(monkeypatch, "old", {"2": NO_CHANGE})
    assert error(("old", {}), "local-commit", trigger_comment_id=123) == rc.NO_PUSH


def test_the_post_freshen_head_is_the_untouched_baseline(monkeypatch):
    _after(monkeypatch, "old", {"2": NO_CHANGE})
    assert (
        error(
            ("old", {}),
            "merge-of-base",
            agent_baseline="merge-of-base",
            trigger_comment_id=123,
        )
        is None
    )


def test_either_lookup_failing_is_could_not_query(monkeypatch):
    _after(monkeypatch, "old", {})
    assert error(None) == rc.COULD_NOT_QUERY
    monkeypatch.setattr(rw, "coder_reply_snapshot", lambda *a, **k: None)
    assert error(("old", {})) == rc.COULD_NOT_QUERY


# ── the legacy all-DECLINED table, while older prompts drain ─────────────────

_TABLE = "| finding | FIXED | DECLINED(reason) |\n|---|---|---|\n"


def test_an_all_declined_table_on_an_untouched_worktree_still_completes(
    monkeypatch,
):
    declined = (
        f"{MARKER}\n{DONE}\n\n{_TABLE}| a.py:1 — bug | | DECLINED — spec none |\n"
    )
    _after(monkeypatch, "old", {"2": declined})
    effects = []
    assert (
        error(
            ("old", {}),
            forwarded_feedback="- [BLOCKING] a.py:1 — bug",
            effects=effects,
        )
        is None
    )
    assert effects == []  # nothing to record for redelivery suppression


def test_a_claimed_fix_without_a_push_is_not_completion(monkeypatch):
    fixed = f"{MARKER}\n{DONE}\n\n{_TABLE}| a.py:1 — bug | FIXED | |\n"
    _after(monkeypatch, "old", {"2": fixed})
    assert error(("old", {}), forwarded_feedback="- [BLOCKING] a.py:1 — bug") == (
        rc.NO_PUSH
    )


# ── the resumed turn (66ffb7a) ───────────────────────────────────────────────


def test_only_the_known_misses_get_an_instruction():
    assert "did not observe a pushed PR head" in rc.continuation_instruction(
        rc.NO_PUSH, unchanged_head=True
    )
    assert "NO_CHANGE reply" in rc.continuation_instruction(
        rc.NO_REPLY, unchanged_head=True
    )
    pushed = rc.continuation_instruction(rc.NO_REPLY, unchanged_head=False)
    assert "do not claim NO_CHANGE" in pushed
    assert rc.continuation_instruction(rc.COULD_NOT_QUERY, unchanged_head=True) == ""
    assert (
        rc.continuation_instruction("remote PR head 'x' ...", unchanged_head=True) == ""
    )


def _route(**over):
    wire = {
        "flow": "address_review",
        "full": {"provider": "codex", "model": "wrong-model", "extra_args": ["--x"]},
        "fallbacks": [
            {
                "provider": "claude",
                "model": "recorded-model",
                "profile": "claude-backup",
                "extra_args": ["--claude-only"],
            }
        ],
    }
    return FlowRoute.from_wire({**wire, **over})


def test_the_continuation_reuses_the_recorded_claude_route(monkeypatch, tmp_path):
    attempts = [
        {
            "profile": "claude-backup",
            "runtime": "claude",
            "model": "recorded-model",
            "tier": "standard",
        }
    ]
    final = {"final_provider": "claude", "final_backend": ""}
    cfg = rc.continuation_config(_route(), attempts, final)
    assert cfg is not None and cfg.model == "recorded-model"
    seen = {}
    done = RunOutcome(True, "ok")
    monkeypatch.setattr(rc.gitops, "head_sha", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(
        rc, "run_agent", lambda wt, prompt, **kw: seen.update(kw, prompt=prompt) or done
    )
    out = rc.resume_continuation(
        cfg,
        "session-499",
        tmp_path,
        rc.continuation_prompt("publish it", "contract"),
        repo="o/r",
        pr=7,
        branch="b",
        settings=None,
        env={"E": "1"},
    )
    assert out is done
    assert seen["provider"] == "claude" and seen["max_turns"] == 1
    assert seen["extra_args"] == ["--claude-only", "--resume", "session-499"]
    assert seen["publish_guard"] is True
    assert "ONE final continuation turn" in seen["prompt"]
    assert seen["prompt"].endswith("publish it\n\ncontract")


def test_a_resumed_turn_refused_for_want_of_a_login_is_a_provider_auth_fault(
    monkeypatch, tmp_path
):
    # spec 029 FR-011: the resumed turn calls `run_agent` directly.
    refused = RunOutcome(
        False, "", subtype="error_during_execution", stderr_tail="401 Unauthorized"
    )
    monkeypatch.setattr(rc.gitops, "head_sha", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(rc, "run_agent", lambda *a, **k: refused)
    kw = {"repo": "o/r", "pr": 7, "branch": "b", "settings": None, "env": {}}
    out = rc.resume_continuation(_route().fallbacks[0], "s-1", tmp_path, "p", **kw)
    assert out.subtype == "provider_auth_fault" and out.provider == "claude"
    assert out.terminal_reason == "401 Unauthorized"


@pytest.mark.parametrize(
    "attempts, final",
    [
        ([], {"final_provider": "claude"}),
        ([{"profile": "nope", "runtime": "claude"}], {"final_provider": "claude"}),
        (
            [{"profile": "claude-backup", "runtime": "claude", "model": "other"}],
            {"final_provider": "claude"},
        ),
        (
            [
                {
                    "profile": "claude-backup",
                    "runtime": "claude",
                    "model": "recorded-model",
                }
            ],
            {"final_provider": "codex"},
        ),
    ],
)
def test_an_unprovable_route_has_no_continuation(attempts, final):
    assert rc.continuation_config(_route(), attempts, final) is None


@pytest.mark.parametrize("session", ["", None, "bad id with spaces", "x" * 201])
def test_no_resume_without_claude_and_a_valid_session(monkeypatch, tmp_path, session):
    monkeypatch.setattr(rc, "run_agent", lambda *a, **k: pytest.fail("no resume"))
    claude = _route().fallbacks[0]
    kw = {"repo": "o/r", "pr": 7, "branch": "b", "settings": None, "env": {}}
    assert rc.resume_continuation(claude, session, tmp_path, "p", **kw) is None
    assert rc.resume_continuation(_route().full, "s-1", tmp_path, "p", **kw) is None
    assert rc.resume_continuation(None, "s-1", tmp_path, "p", **kw) is None


def test_the_contract_offers_push_or_a_marked_explanation():
    from autop_runner.executor.prompts import Conventions

    text = rc.completion_contract("feat/x", 123, Conventions())
    assert "commit and push it to `feat/x`" in text
    assert f"{MARKER}\n{DONE}\n{ANCHOR}\nNO_CHANGE:\nreason:" in text
    assert "autopilot" not in text
    assert ANCHOR not in rc.completion_contract("feat/x", None, Conventions())
    # Spec 301: a review-body round's prompt names its review anchor.
    review = rc.completion_contract("feat/x", None, Conventions(), review_id=5317844699)
    assert f"{MARKER}\n{DONE}\n{REVIEW_ANCHOR}\nNO_CHANGE:\nreason:" in review
    assert rc.no_change_marker("12;rm") == "" and rc.comment_id(True) == ""
