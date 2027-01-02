"""Runner protocol constants.

The range is negotiated on `register` and every `claim`: the plane and the
runner pick the highest common version, record it on the attempt, and never
switch mid-attempt. Disjoint ranges get HTTP 426 and the runner drains.

Rule (workspace AGENTS.md): a wire-message change bumps this range here and
in `atc/atc/protocol.py` in the same change set. Widening `PROTOCOL_MAX` is the
normal move; raising `PROTOCOL_MIN` retires a version and needs a release note.
"""

# 16 raised the floor too (spec 027): an older plane cannot name the identity a
# job commits as, so this runner drains on its 426 instead of claiming jobs it
# would have to refuse one by one.
PROTOCOL_MIN = 16
# 2 adds GET /api/runner/v1/enrollment (D70), used by `autop runner setup`;
# 3 adds prepare_repo (clone on the plane's request; packet.runner_id
# addresses one runner); 4 honours `packet.recover` on implement: the no-agent
# exact-SHA credential recovery (core 5885ecf, D78) and runs the
# `issue_mention` kind (core f10f526, D86) — the plane offers such a job only
# at a negotiated version >= 4 (`packet.min_protocol`); 5 runs the
# `reap_worktrees` kind: remove this runner's finished and stalled worktrees
# of one repo (spec 306, D94 item 4), offered only at >= 5.
# atc/atc/protocol.py carries the same value.
# 6 recognizes `implementation_blocked` terminal handoffs (control C9).
# 7 — isolated Codex `retro` analyst (control C11)
# 8 is reserved by spec 004's service-information change (ATC PR #16).
# 9 — implement runs configured pre-review before PR creation (control C12).
# 10 — implement self-reviews then creates a draft for separate pre-review (C15).
# 11 — `epic_finalize` honours `packet.epic_repo` / `packet.closes`: a release
#      in another repository names its epic as `owner/repo#N` (spec 012).
# 12 — safe staging of declared pinned inputs (control spec 005 US4). The spec
#      names 11, taken on main by spec 012 first; a protocol-11 runner stages
#      only the four fixed documents, so the expanded packet needs 12.
# 13 — `pre_review` and the PR repair jobs (`ci_fix`, `conflict_fix`,
#      `address_review`, `apply_suggestion`, `address_issue_comment`) stage the
#      closing issue's pinned `spec` to `.autop/spec/`, replacing any stale copy
#      (control C39, atc#54; `flowkit.stage_packet_spec`).
# 14 — pr_review packets carry the repository's approval gate (control spec
#      018). The epic named 13, taken on main by C39 first; a protocol-13
#      runner ignores the gate and would approve past a gated finding.
# 15 — ci_fix terminal reports may carry a `ci_failure` classification
#      (control spec 020)
# 16 — the claim reply carries git_identity; the runner commits as it says (spec 027)
# 17 — the `epic_human_followups` kind: a tool-free analyst reads an epic's
#      frozen post-release source bundle (control spec 023 US2/US3; the
#      branch first took 16, which spec 027 claimed on main first)
# 18 — register carries runtime_auth: each configured runtime's login state
#      from the worker's probe (spec 029)
# 19 — runs the read-only `project_audit` kind and returns validated findings
#      and a rendered report (control spec 035); offered only at >= 19. The
#      epic first took 16, which spec 027 claimed on main first (17 and 18
#      followed).
# 20 — runner control: register reports execution/helper, claim replies carry
#      control_requested, and the helper uses GET/POST /control (spec 028).
# 21 — runner and helper load samples (control spec 028 US8).
# 22 — the review_arbitration kind: one fresh reviewer-route session rules on
#      a coder's decline (control spec 045); offered only at >= 22. 20 and 21
#      are spec 028's.
# 23 — the `authoring_turn` kind: one turn of the console's issue-authoring
#      chat (spec 042 US6); the plane offers it only at >= 23 (atc AUTHORING).
#      The spec names 19, taken on main by spec 035 first, then 20 to 22 by
#      specs 028 and 045 (atc R042-17).
# 24 — per-repository read-only tokens for project audit fetches.
# 25 — the `setup_turn` kind: one turn of the console's project-setup chat
#      (spec 044 US2); the plane offers it only at >= 25 (atc SETUP_TURN) and
#      the reserved interactive lane asks for both interactive kinds there.
# 26 — epic_finalize terminal reports may carry structured findings (control spec 060)
# 27 — routes carry `runner_runtimes` (the claiming runner's offered runtimes);
#      the plane may hand a job to a runner offering only a configured fallback's
#      runtime (control spec 065).
# 28 — epic_finalize packets carry the epic's title and a bounded excerpt
#      (epic_title, epic_excerpt; control spec 071).
# 29 — the non-mutating `comment_interpret` job kind (control spec 074 US5).
# 30 — pre_review packets may carry skip_files; verdict reports may carry
#      unreviewed_oversized (control spec 077).
# 31 — implement packets of direct epic stories carry epic_direct and need it
#      (control spec 078).
# 32 — pr_review packets may carry the closing issue's pinned `spec` (in
#      implement's shape); the runner stages it beside the PR checkout and names
#      its paths to the reviewer (runner R048, shop-web#344). Older runners
#      ignore it and keep the SPEC anchor excerpt, so the plane gates nothing.
# 33 — agent packets may carry read_repos and need it (control spec 079). The
#      plane must require this version because released protocol-32 runners do
#      not prepare sibling checkouts or route their read-only credentials.
# 34 — run outcomes may report bounded guard refusals made beneath a gate
#      (control spec 086); mobile runners report ready tools, check states and
#      installed versions at registration (control spec 087 US5). The plane
#      shares the number: both are optional fields an older 34 runner omits.
# 35 — a runner's implementation hold accepts an open blocker labelled
#      release-ready (control spec 098).
# 36 — authoring_turn results may carry items[].assignees (control spec 099);
#      not gated.
# 37 — pre_review routes carry provider-independent effort and no cheap tier
#      (control spec 101 US1).
# 38 — implement packets carry pre_review_follows when a configured pre-review
#      reviews the draft: the coder skips its own dedicated code review
#      (control C101). Not gated: an older runner keeps the full self-review.
# 39 — solo planes announce `profile` at registration and `repo.git_dir` in
#      claims, offer jobs only at 39 or later, and serve lease-bound forge calls
#      (control spec 106).
# 40 — solo claims carry repo.github_repo for read-only gh. Mirrored revision
#      and CI repair packets carry github_pr; solo CI repair requires 40.
PROTOCOL_MAX = 40
SOLO_RUNNER = 39
SOLO_GITHUB = 40
SPEC_INPUTS = 12
REPAIR_SPEC = 13
APPROVAL_GATE = 14
# atc's CI_CLASSIFICATION: below it, ci_fix asks for and reports no verdict.
CI_CLASSIFICATION = 15
# atc's HUMAN_FOLLOWUPS: the plane offers `epic_human_followups` only at >= 17.
HUMAN_FOLLOWUPS = 17
# atc's PROJECT_AUDIT: below it, the plane never offers a `project_audit` job.
PROJECT_AUDIT = 24
# atc's REVIEW_ARBITRATION: the plane offers `review_arbitration` only at >= 22.
REVIEW_ARBITRATION = 22
# atc's AUTHORING: the plane offers `authoring_turn` only at >= 23.
AUTHORING_TURN = 23
# atc's SETUP_TURN: the plane offers `setup_turn` only at >= 25.
SETUP_TURN = 25
# atc's EPIC_FINDINGS: epic_finalize reports structured defects at >= 26.
EPIC_FINDINGS = 26
# atc's COMMENT_INTERPRET: below it a runner has no unified-comment parser.
COMMENT_INTERPRET = 29
# atc's READ_REPOS: below it the plane never offers a packet with read_repos.
READ_REPOS = 33
# atc's AUTOP_BLOCKERS: below it the runner omits guard-refusal evidence.
AUTOP_BLOCKERS = 34
# atc's READY_BLOCKER: below it every open implementation blocker remains a hold.
READY_BLOCKER = 35

# Defaults mirror the plane's; the server's values win after negotiation.
DEFAULT_CLAIM_WAIT_SECONDS = 30
DEFAULT_LEASE_SECONDS = 60
DEFAULT_HEARTBEAT_SECONDS = 15

# Flow kinds a runner may be asked to execute. Names are the Autopilot core's
# and must not drift (spec FR-021).
FLOWS: tuple[str, ...] = (
    "implement",
    "ci_fix",
    "address_review",
    "address_issue_comment",
    "issue_mention",
    "apply_suggestion",
    "conflict_fix",
    "epic_finalize",
    "pr_review",
    "pre_review",
    "retro",
    "epic_human_followups",
    "sweep_llm",
    "migration",
    "project_audit",
    "review_arbitration",
    "authoring_turn",
    "setup_turn",
    "comment_interpret",
)

RUNTIMES: tuple[str, ...] = ("claude", "codex", "gemini", "kimi")  # D32
# atc's RUNNER_CONTROL: below it the runner is never handed a control request
# (control spec 028 FR-003), so claims need not go out one slot at a time.
RUNNER_CONTROL = 20
CONTROL = RUNNER_CONTROL
# atc's RUNNER_LOAD: below it the worker never starts the load sampler.
RUNNER_LOAD = 21
# A runner control record still in flight (control spec 028): the worker
# waits while the plane's answer is one of these.
CONTROL_NON_TERMINAL = ("requested", "waiting", "running")
# A finished record; with `{"state": null}` (no record) the wait ends.
CONTROL_TERMINAL = ("succeeded", "failed", "cancelled")
