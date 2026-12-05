"""The pre-agent credential check and the credential outcome vocabulary.

Ported from dispatcher.py @f597b8d (#469, on 0471f06 #432):
`preflight_repo_credential`, `CredentialPreflight`, `CREDENTIAL_INVALID`, and
the per-flow preflight that stops a job before any agent is handed it. Two
outcomes carry a credential cause (fb0ed26 #439, f597b8d):

* `credential_invalid` — the job's publishing credential is refused. The run
  is retryable, is charged no attempt, gets no issue-level needs-human and no
  board move; the plane records one incident per (workspace, project, org)
  and clears it when a later token is issued.
* `publication_check_auth_failed` — every other authentication fault on the
  publication proof: the worktree is kept and the card blocked, with one
  per-org incident instead of a per-issue needs-human.

Autop adaptation: the core classified git's stderr ("Invalid username or
token" …). Autop's credential helper prints nothing when the broker refuses,
so git only says "could not read Username"; the cause is the broker's
refusal (`credentials.broker.Refusal`), read in-process. A stale-lease
refusal is fencing, never a credential incident: the broker has already
marked the session lost, so the job ends as a lost lease does.
"""

from __future__ import annotations

import dataclasses
import logging
import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any

from autop_runner import gitenv
from autop_runner.credentials import broker as brokers
from autop_runner.executor.diagnostics import bounded_diagnostic
from autop_runner.executor.gitops import sh

log = logging.getLogger("autop.runner.credentials")

CREDENTIAL_INVALID = "credential_invalid"
AUTH_FAILED = "publication_check_auth_failed"
CREDENTIAL_SUBTYPES = frozenset({CREDENTIAL_INVALID, AUTH_FAILED})
PREFLIGHT_TIMEOUT_SECONDS = 30  # the core's `_CREDENTIAL_PREFLIGHT_TIMEOUT_SECONDS`


@dataclasses.dataclass(frozen=True)
class Preflight:
    """One read-only credential check before an agent is handed a job."""

    state: str  # ok | unavailable | credential_invalid | fenced
    detail: str = ""


def mark(env: Mapping[str, str] | None) -> int:
    """A refusal mark on the broker behind `env` (-1 when there is none)."""
    live = brokers.for_env(env)
    return live.mark() if live is not None else -1


def refusal_since(env: Mapping[str, str] | None, since: int) -> brokers.Refusal | None:
    """The broker's refusal after `since`, when a git/gh call just failed."""
    live = brokers.for_env(env)
    if live is None or since < 0:
        return None
    return live.refusal_since(since)


def refusal_detail(refusal: brokers.Refusal) -> str:
    """Operator evidence for a refusal: the plane's own sentence, bounded."""
    # Not "token: …": the redactor rightly reads that as a secret assignment.
    return bounded_diagnostic(f"Autop refused the job credential — {refusal.reason}")


def preflight_repo_credential(
    repo_dir: pathlib.Path, env: Mapping[str, str] | None
) -> Preflight:
    """The core's read-only proof, failing open on anything but a credential.

    First the broker is asked for a token in-process (a public repository's
    `ls-remote` never calls the helper, so git alone could not see a paused
    project); then `git ls-remote --exit-code origin HEAD` under the exact job
    environment proves the helper wiring end to end. Only a broker refusal
    blocks: a transport blip, a timeout, or an auth-shaped git failure with a
    token issued stays with each flow's own fail-closed paths.
    """
    live = brokers.for_env(env)
    if live is not None:
        refusal = live.probe()
        if refusal is not None and refusal.kind in {"credential", "fenced"}:
            state = CREDENTIAL_INVALID if refusal.kind == "credential" else "fenced"
            return Preflight(state, refusal_detail(refusal))
    since = mark(env)
    try:
        result = sh(
            ["git", "ls-remote", "--exit-code", "origin", "HEAD"],
            cwd=str(repo_dir),
            env=dict(env) if env is not None else None,
            timeout=PREFLIGHT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Preflight(
            "unavailable", f"credential preflight could not run: {type(exc).__name__}"
        )
    if result.returncode == 0:
        return Preflight("ok")
    refusal = refusal_since(env, since)
    if refusal is not None and refusal.kind == "credential":
        return Preflight(CREDENTIAL_INVALID, refusal_detail(refusal))
    if refusal is not None and refusal.kind == "fenced":
        return Preflight("fenced", refusal_detail(refusal))
    return Preflight(
        "unavailable",
        bounded_diagnostic(
            result.stderr or result.stdout or f"git returned rc={result.returncode}"
        ),
    )


def facts(state: str, detail: str) -> dict[str, Any]:
    """The free-form report key the plane reads (no wire change)."""
    return {"credential": {"state": state, "detail": bounded_diagnostic(detail, 500)}}


def run_facts(outcome: Any) -> dict[str, Any]:
    """`facts` for a run whose publication proof ended on a credential cause."""
    subtype = getattr(outcome, "subtype", "")
    if subtype not in CREDENTIAL_SUBTYPES:
        return {}
    detail = getattr(outcome, "completion_detail", "") or getattr(outcome, "result", "")
    return facts(subtype, str(detail))


def preflight(session: Any, repo_dir: pathlib.Path, env: Mapping[str, str]):
    """The per-flow gate before any agent starts (the core's
    `_preflight_queued_agent_job` / implement's preflight). Returns None to
    proceed, or the terminal `Outcome` that ends the job with no agent run."""
    from autop_runner.worker import Outcome

    try:
        check = preflight_repo_credential(repo_dir, env)
    except gitenv.UnsafeRepositoryConfig:
        raise
    except Exception as exc:  # noqa: BLE001 — the preflight must never strand a job
        log.warning("credential preflight unavailable: %s", type(exc).__name__)
        return None
    lost = getattr(session, "lost", None)
    if check.state == "fenced" or (lost is not None and lost.is_set()):
        # The broker already marked the session lost: the terminal report is
        # dropped, exactly as for a stale heartbeat.
        return Outcome("abandoned", {"reason": "lease lost"}, effect_free=True)
    if check.state != CREDENTIAL_INVALID:
        if check.state == "unavailable":
            log.info("credential preflight inconclusive: %s", check.detail)
        return None
    log.warning("credential preflight blocked agent dispatch: %s", check.detail)
    if hasattr(session, "emit"):
        session.emit("log", line=f"credential preflight blocked: {check.detail}")
    # Nothing ran and nothing reached GitHub. Not `retryable` on the wire: a
    # requeue would spin through every attempt while the credential is still
    # refused; the plane settles it uncharged and a later sweep re-dispatches.
    return Outcome(
        "failed",
        {
            "note": f"{CREDENTIAL_INVALID}: {check.detail}",
            **facts(CREDENTIAL_INVALID, check.detail),
        },
        effect_free=True,
    )
