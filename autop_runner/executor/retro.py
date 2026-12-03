"""`retro`, runner side: the tool-free retrospective analyst.

Ported from dispatcher.py @48839d0 `retro` (13019) — the analyst run, its one
strict-JSON format retry, and the failure details — with retro.py's
`parse_proposals`, `proposal_fingerprint` and `render_proposal_body`
(378-440). Split (D38): the plane compiles the bounded evidence packet from
its own job history (the core read local state files) and, later, dedupes and
files the proposals; the runner only runs the model. Claude retains the
core's no-tools run (`--tools ""`); Codex uses an ephemeral app-server thread
without execution environments (C11). Both have no GitHub
credentials at all — reviewer text in the evidence is untrusted, so prompt
injection cannot turn classification into a filesystem or GitHub action.

Divergence: the core allowed exactly its own two repositories as proposal
targets; the plane ships the allowed set per job (`allowed_repos`).
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from autop_runner.credentials.env import STRIPPED
from autop_runner.executor.outcome import RunOutcome
from autop_runner.executor.retro_codex import run_codex_analyst
from autop_runner.executor.routing import AgentConfig, reclassified
from autop_runner.executor.runtime import run_agent
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.gitenv import scrub as scrub_git_env
from autop_runner.worker import LeaseSession, Outcome

MAX_PROPOSALS = 3
MAX_PROPOSAL_TITLE_CHARS = 256
MAX_PROPOSAL_BODY_CHARS = 65_536
_FORMAT_REMINDER = (
    "\n\nThis is a strict JSON format reminder: your previous response "
    "was not a valid proposal array. Return ONLY a JSON array (no "
    "Markdown fence, explanation, or extra keys) with at most three "
    "objects containing exactly title, body, and repo."
)


def render_proposal_body(body: str, fingerprint: str) -> str:
    return body.rstrip() + f"\n\n<!-- retro-fp: {fingerprint} -->\n"


def proposal_fingerprint(title: str, body: str, repo: str) -> str:
    def normalize(value: str) -> str:
        return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()

    canonical = json.dumps(
        {"body": normalize(body), "repo": normalize(repo), "title": normalize(title)},
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"


def parse_proposals(text: str, allowed_repos: set[str]) -> list[dict] | None:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list) or len(value) > MAX_PROPOSALS:
        return None
    required = {"title", "body", "repo"}

    def valid_issue_field(field: object, max_chars: int) -> bool:
        # NUL cannot be passed to argv, and GitHub rejects fields past these
        # limits: reject before a proposal can poison every retry.
        return (
            isinstance(field, str)
            and bool(field.strip())
            and "\x00" not in field
            and len(field) <= max_chars
        )

    proposals = []
    for item in value:
        if not (
            isinstance(item, dict)
            and set(item) == required
            and valid_issue_field(item["title"], MAX_PROPOSAL_TITLE_CHARS)
            and valid_issue_field(item["body"], MAX_PROPOSAL_BODY_CHARS)
            and isinstance(item["repo"], str)
            and bool(item["repo"].strip())
            and item["repo"] in allowed_repos
        ):
            return None
        fingerprint = proposal_fingerprint(item["title"], item["body"], item["repo"])
        if (
            len(render_proposal_body(item["body"], fingerprint))
            > MAX_PROPOSAL_BODY_CHARS
        ):
            return None
        proposals.append({**item, "fingerprint": fingerprint})
    return proposals


def analyst_prompt(evidence: Mapping[str, Any], allowed_repos: list[str]) -> str:
    repos = " or ".join(allowed_repos) or "(none)"
    return (
        "You are the Autop retrospective analyst. Analyze the bounded "
        "evidence packet below. Transcript contents are never included; "
        "transcript paths are reference metadata only. "
        "Never edit files, run git, or create GitHub issues. Return ONLY "
        "a JSON array of at most three objects with exactly title, body, and repo. "
        f"`repo` must be {repos}. Each body must cover problem, evidence, and "
        "proposed change. Return [] when there is no actionable systemic pattern.\n\n"
        + json.dumps(evidence, separators=(",", ":"))
    )


def analyst_env(base_env: Mapping[str, str] | None) -> dict[str, str]:
    """No repository credentials of any kind (the core's `analyst_env`): the
    runner's own tokens and any inherited GitHub token are removed, and no
    per-job broker exists. The CLI keeps its own login (D34)."""
    base = dict(os.environ if base_env is None else base_env)
    return {
        k: v
        for k, v in scrub_git_env(base).items()
        if k not in STRIPPED
        and not k.startswith(("GIT_CONFIG_", "AUTOP_", "AUTOPILOT_"))
    }


def run_analyst(
    session: LeaseSession,
    text: str,
    *,
    settings: RuntimeSettings,
    cfg: AgentConfig,
    env: dict[str, str],
    prefix: str = "autop-retro-",
) -> RunOutcome:
    """One tool-free analyst turn in an empty temporary directory: Claude
    with `--tools ""`, Codex without an execution environment (C11). A refused
    analyst login is a `provider_auth_fault` (spec 029 FR-011), for every
    analyst that shares this run (retro, epic_human_followups)."""
    return reclassified(
        _analyst_turn(session, text, settings, cfg, env, prefix), cfg.provider
    )


def _analyst_turn(
    session: LeaseSession,
    text: str,
    settings: RuntimeSettings,
    cfg: AgentConfig,
    env: dict[str, str],
    prefix: str,
) -> RunOutcome:
    sink = session.sink()
    with tempfile.TemporaryDirectory(prefix=prefix) as scratch:
        if cfg.provider == "codex":
            return run_codex_analyst(
                Path(scratch),
                text,
                settings=settings,
                cfg=cfg,
                env=env,
                sink=sink,
                cancel=session.abort,
            )
        return run_agent(
            Path(scratch),
            text,
            settings=settings,
            max_turns=cfg.max_turns,
            model=cfg.model,
            provider="claude",
            thinking_tokens=cfg.thinking_tokens,
            effort=cfg.effort,
            extra_args=[*cfg.extra_args, "--tools", ""],
            env=env,
            sink=sink,
            evidence_key=session.job["job_id"],
            cancel=session.abort,
        )


def make_retro_executor(
    settings: RuntimeSettings, base_env: Mapping[str, str] | None = None
):
    def execute(session: LeaseSession) -> Outcome:
        packet = session.packet
        allowed = [str(r) for r in packet.get("allowed_repos") or []]
        full = dict((packet.get("route") or {}).get("full") or {})
        cfg = AgentConfig.from_wire(full)
        if cfg.provider not in {"claude", "codex"}:
            return Outcome(
                "failed",
                {"note": "retro requires claude or codex"},
                retryable=False,
                effect_free=True,
            )
        prompt = analyst_prompt(packet.get("evidence") or {}, allowed)
        sink = session.sink()
        sink.update(last_action="analysing retrospective evidence")
        env = analyst_env(base_env)

        def analyse(text: str) -> RunOutcome:
            return run_analyst(session, text, settings=settings, cfg=cfg, env=env)

        outcome = analyse(prompt)
        proposals = (
            parse_proposals(outcome.result, set(allowed)) if outcome.ok else None
        )
        if outcome.ok and proposals is None and not session.abort.is_set():
            outcome = analyse(prompt + _FORMAT_REMINDER)
            proposals = (
                parse_proposals(outcome.result, set(allowed)) if outcome.ok else None
            )
        cap = cfg.max_turns
        if proposals is not None:
            return Outcome(
                "succeeded", {"run": outcome.to_wire(cap=cap), "proposals": proposals}
            )
        if outcome.ok:
            failed = RunOutcome(
                False,
                "analyst response was not a valid JSON proposal array",
                subtype="invalid_analyst_output",
            )
            detail = failed.result
        else:
            failed = outcome
            details = [failed.headline(cap)]
            if failed.terminal_reason:
                details.append(f"terminal reason: {failed.terminal_reason}")
            if failed.errors:
                details.append(
                    "runtime errors: " + "; ".join(str(e) for e in failed.errors)
                )
            if failed.result and failed.result not in details[0]:
                details.append(f"result: {failed.result}")
            detail = "; ".join(details)
        text = " ".join(detail.split())
        if len(text) > 4_000:
            text = text[:4_000] + "… [diagnostic capped]"
        # Read-only analysis: retrying it is safe (the plane decides when).
        return Outcome(
            "failed",
            {"run": failed.to_wire(cap=cap), "note": text or "no diagnostic returned"},
            retryable=True,
            effect_free=True,
        )

    return execute
