"""Credential causes of a failed publication, and the pre-agent preflight.

Ported from example-org/autopilot-core tests/test_credential_incidents.py (f597b8d,
#469 on 0471f06 #432) and tests/test_run_outcome.py / test_dispatcher.py
(fb0ed26 #439): preflight argv and fail-open cases, the auth retry and the
positive-only branch-ref fallback, the distinct `publication_check_auth_failed`
and `credential_invalid` outcomes, and no second push on an auth verdict.
Autop adaptation under test: the cause is the per-job broker's refusal
(read in-process), not git's stderr, and a stale-lease refusal is fencing.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from autop_runner.credentials import broker as brokers
from autop_runner.executor import (
    credential_check,
    gitops,
    publication,
    publication_push,
    remote_proof,
)
from autop_runner.executor.outcome import RunOutcome

BEFORE, EXPECTED, OTHER = "a" * 40, "b" * 40, "c" * 40
SOCKET = "/tmp/autop-test-broker.sock"
ENV = {"AUTOP_TOKEN_SOCKET": SOCKET}


class FakeBroker:
    """The executor-facing half of `TokenBroker`: marks, refusals, probe."""

    def __init__(self, probe: brokers.Refusal | None = None):
        self.count, self.last, self.probe_answer = 0, None, probe
        self.probes = 0

    def refuse(self, kind: str, reason: str) -> None:
        self.count += 1
        self.last = brokers.Refusal(kind, reason)

    def mark(self) -> int:
        return self.count

    def refusal_since(self, mark: int):
        return self.last if self.count > mark else None

    def probe(self):
        self.probes += 1
        if self.probe_answer is not None:
            self.refuse(self.probe_answer.kind, self.probe_answer.reason)
        return self.probe_answer


@pytest.fixture
def broker(monkeypatch):
    fake = FakeBroker()
    monkeypatch.setitem(brokers._LIVE, SOCKET, fake)
    monkeypatch.setattr(remote_proof, "LOOKUP_RETRY_SECONDS", 0)
    monkeypatch.setattr(publication, "PR_LOOKUP_RETRY_SECONDS", 0)
    return fake


def _cp(stdout="", rc=0, stderr=""):
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def fake_sh(monkeypatch, handler):
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        answer = handler(args)
        if answer is None:
            pytest.fail(f"unexpected command: {args}")
        return answer

    for module in (gitops, remote_proof, publication, credential_check):
        monkeypatch.setattr(module, "sh", run)
    return calls


# ── the pre-agent preflight (0471f06, f597b8d) ───────────────────────────────


def test_preflight_runs_the_read_only_probe_under_the_job_env(
    broker, monkeypatch, tmp_path
):
    calls = fake_sh(monkeypatch, lambda a: _cp("x\tHEAD\n"))
    check = credential_check.preflight_repo_credential(tmp_path, ENV)
    assert check.state == "ok"
    assert broker.probes == 1
    ((args, kwargs),) = calls
    assert args == ["git", "ls-remote", "--exit-code", "origin", "HEAD"]
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["env"] == ENV
    assert kwargs["timeout"] == credential_check.PREFLIGHT_TIMEOUT_SECONDS


def test_a_refused_credential_blocks_before_git_runs(monkeypatch, tmp_path):
    fake = FakeBroker(brokers.Refusal("credential", "the project is paused"))
    monkeypatch.setitem(brokers._LIVE, SOCKET, fake)
    calls = fake_sh(monkeypatch, lambda a: None)
    check = credential_check.preflight_repo_credential(tmp_path, ENV)
    assert check.state == credential_check.CREDENTIAL_INVALID
    assert "the project is paused" in check.detail
    assert calls == []


def test_a_refusal_during_ls_remote_is_classified_by_the_broker(
    broker, monkeypatch, tmp_path
):
    """The helper printed nothing: git's stderr names no cause at all."""

    def handler(args):
        broker.refuse("credential", "Autop Coder is not installed on this repository")
        return _cp(rc=128, stderr="fatal: could not read Username: terminal prompts")

    fake_sh(monkeypatch, handler)
    check = credential_check.preflight_repo_credential(tmp_path, ENV)
    assert check.state == credential_check.CREDENTIAL_INVALID
    assert "not installed" in check.detail


@pytest.mark.parametrize(
    "answer",
    [
        _cp(rc=128, stderr="fatal: unable to access: Could not resolve host"),
        _cp(rc=128, stderr="remote: Invalid username or token."),
    ],
)
def test_preflight_fails_open_without_a_broker_refusal(
    broker, monkeypatch, tmp_path, answer
):
    """Only the broker's refusal blocks: a transport blip, or an auth-shaped
    failure with a token issued, stays with each flow's own paths."""
    fake_sh(monkeypatch, lambda a: answer)
    assert credential_check.preflight_repo_credential(tmp_path, ENV).state == (
        "unavailable"
    )


def test_preflight_fails_open_when_the_git_probe_times_out(
    broker, monkeypatch, tmp_path
):
    def run(args, **kwargs):
        raise credential_check.subprocess.TimeoutExpired(args, 30)

    monkeypatch.setattr(credential_check, "sh", run)
    check = credential_check.preflight_repo_credential(tmp_path, ENV)
    assert check.state == "unavailable" and "TimeoutExpired" in check.detail


def test_a_plane_outage_during_the_probe_fails_open(monkeypatch, tmp_path):
    fake = FakeBroker(brokers.Refusal("unavailable", "Autop answered 503"))
    monkeypatch.setitem(brokers._LIVE, SOCKET, fake)
    fake_sh(monkeypatch, lambda a: _cp("x\tHEAD\n"))
    assert credential_check.preflight_repo_credential(tmp_path, ENV).state == "ok"


def _session():
    lost, abort = threading.Event(), threading.Event()
    events = []
    return SimpleNamespace(
        lost=lost,
        abort=abort,
        lose=lambda: (lost.set(), abort.set()),
        emit=lambda kind, **d: events.append((kind, d)),
        events=events,
    )


def test_the_flow_gate_ends_the_job_uncharged_with_no_agent(monkeypatch, tmp_path):
    fake = FakeBroker(brokers.Refusal("credential", "the project is paused"))
    monkeypatch.setitem(brokers._LIVE, SOCKET, fake)
    session = _session()
    outcome = credential_check.preflight(session, tmp_path, ENV)
    assert outcome.state == "failed"
    # Effect-free and not a wire retry: a requeue would spin every attempt
    # while the credential is still refused.
    assert outcome.effect_free is True and outcome.retryable is False
    assert outcome.detail["credential"]["state"] == "credential_invalid"
    assert "the project is paused" in outcome.detail["credential"]["detail"]
    assert "run" not in outcome.detail
    assert outcome.detail["note"].startswith("credential_invalid:")


def test_a_fenced_probe_ends_the_job_as_a_lost_lease(monkeypatch, tmp_path):
    fake = FakeBroker(brokers.Refusal("fenced", "lease is superseded"))
    monkeypatch.setitem(brokers._LIVE, SOCKET, fake)
    session = _session()
    session.lose()  # what the real broker's `on_stale` does
    outcome = credential_check.preflight(session, tmp_path, ENV)
    assert outcome.state == "abandoned" and outcome.effect_free
    assert "credential" not in outcome.detail


def test_a_healthy_gate_lets_the_flow_run(broker, monkeypatch, tmp_path):
    fake_sh(monkeypatch, lambda a: _cp("x\tHEAD\n"))
    assert credential_check.preflight(_session(), tmp_path, ENV) is None


# ── the publication proof (fb0ed26, f597b8d) ─────────────────────────────────

LS_REMOTE = ["git", "ls-remote", "--exit-code", "--heads"]
API = [
    "gh",
    "api",
    "repos/acme/app/git/ref/heads/feat%2Fissue-435",
    "--method",
    "GET",
    "--jq",
    ".object.sha",
]


def _verify(tmp_path):
    return publication.verify_branch_publication(
        "acme/app", "feat/issue-435", tmp_path, pre_run_sha=BEFORE, env=ENV
    )


def test_an_auth_fault_retries_once_then_the_api_can_prove_publication(
    broker, monkeypatch, tmp_path
):
    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args[:4] == LS_REMOTE:
            return _cp(rc=128, stderr="remote: Invalid username or token.")
        if args == API:
            return _cp(EXPECTED + "\n")
        return None

    calls = fake_sh(monkeypatch, handler)
    proof = _verify(tmp_path)
    assert proof.state == "published"
    assert [a for a, _ in calls if a[:4] == LS_REMOTE] == [
        [*LS_REMOTE, "origin", "refs/heads/feat/issue-435"]
    ] * 2
    assert all(k.get("env") == ENV for a, k in calls if a[0] == "gh")


def test_an_unresolved_auth_fault_is_its_own_outcome(broker, monkeypatch, tmp_path):
    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args[:4] == LS_REMOTE:
            return _cp(rc=128, stderr="remote: Invalid username or token.")
        if args == API:
            return _cp(rc=1, stderr="HTTP 401: Bad credentials")
        return None

    fake_sh(monkeypatch, handler)
    proof = _verify(tmp_path)
    assert proof.state == "publication_check_auth_failed"
    assert proof.remote_branch_state == "query_failed"
    outcome = publication.publication_verification_failure(
        RunOutcome(True, "agent reported push", pushed=True), proof
    )
    assert outcome.subtype == "publication_check_auth_failed" and not outcome.ok
    assert credential_check.run_facts(outcome)["credential"]["state"] == (
        "publication_check_auth_failed"
    )


def test_api_evidence_of_another_sha_never_reads_as_unpublished(
    broker, monkeypatch, tmp_path
):
    """Positive-only: the fallback may prove the expected SHA, nothing else."""

    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args[:4] == LS_REMOTE:
            return _cp(rc=128, stderr="HTTP 403 forbidden")
        if args == API:
            return _cp(OTHER + "\n")
        return None

    fake_sh(monkeypatch, handler)
    assert _verify(tmp_path).state == "publication_check_auth_failed"


def test_a_refused_credential_is_named_at_once_without_retry(
    broker, monkeypatch, tmp_path
):
    lookups = []

    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args[:4] == LS_REMOTE:
            lookups.append(args)
            broker.refuse("credential", "the project is paused; no publishing tokens")
            return _cp(rc=128, stderr="fatal: could not read Username")
        return None

    fake_sh(monkeypatch, handler)
    proof = _verify(tmp_path)
    assert proof.state == "credential_invalid"
    assert len(lookups) == 1
    assert "the project is paused" in proof.reason()


def test_a_plane_outage_behind_the_helper_is_a_plain_check_failure(
    broker, monkeypatch, tmp_path
):
    lookups = []

    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args[:4] == LS_REMOTE:
            lookups.append(args)
            broker.refuse("unavailable", "Autop answered 503")
            return _cp(rc=128, stderr="fatal: could not read Username")
        return None

    fake_sh(monkeypatch, handler)
    proof = _verify(tmp_path)
    assert proof.state == "publication_check_failed"
    assert len(lookups) == remote_proof.LOOKUP_ATTEMPTS


def test_a_stale_lease_refusal_is_not_a_credential_outcome(
    broker, monkeypatch, tmp_path
):
    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args[:4] == LS_REMOTE:
            broker.refuse("fenced", "lease is superseded")
            return _cp(rc=128, stderr="fatal: could not read Username")
        return None

    fake_sh(monkeypatch, handler)
    assert _verify(tmp_path).state == "publication_check_failed"


# ── the runner's own push stops on an auth verdict ───────────────────────────

PUSH = [
    "git",
    "push",
    "--set-upstream",
    "origin",
    "HEAD:refs/heads/feat/issue-435",
]


def _publish(tmp_path):
    return publication_push.publish_changed_run(
        "acme/app",
        "feat/issue-435",
        tmp_path,
        tmp_path,
        pre_run_sha=BEFORE,
        env=ENV,
    )


def test_a_push_the_broker_refused_is_credential_invalid_at_once(
    broker, monkeypatch, tmp_path
):
    """A public repository's proof would read anonymously and report
    `unpublished_work`; the refusal names the real cause."""
    pushes = []

    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/issue-435\n")
        if args[:2] == ["git", "push"]:
            pushes.append(args)
            broker.refuse("credential", "the project is paused")
            return _cp(rc=128, stderr="fatal: could not read Username")
        return None

    fake_sh(monkeypatch, handler)
    verification = _publish(tmp_path)
    assert verification.state == "credential_invalid"
    assert pushes == [PUSH]
    assert "the project is paused" in verification.reason()


def test_an_auth_proof_is_not_pushed_again(broker, monkeypatch, tmp_path):
    pushes = []

    def handler(args):
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return _cp(EXPECTED + "\n")
        if args == ["git", "symbolic-ref", "--short", "HEAD"]:
            return _cp("feat/issue-435\n")
        if args[:2] == ["git", "push"]:
            pushes.append(args)
            return _cp()
        if args[:4] == LS_REMOTE:
            return _cp(rc=128, stderr="remote: Invalid username or token.")
        if args == API:
            return _cp(rc=1, stderr="HTTP 401: Bad credentials")
        return None

    fake_sh(monkeypatch, handler)
    verification = _publish(tmp_path)
    assert verification.state == "publication_check_auth_failed"
    assert pushes == [PUSH]
