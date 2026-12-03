"""Pure prompt renderer for a project setup conversation (spec 044 US3)."""
# ruff: noqa: E501 -- the public skill's Markdown table stays readable here.

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

ROLE = """\
# Role and hard rules

You are Autop's setup guide. Check first, change second. You only inspect the
prepared clones and draft a write plan; you change nothing yourself. Never
install a GitHub App, create a console project or board, enroll a runner,
handle an enrollment token, App key, provider login or other secret, push,
commit, or run `autop issue add`. The plane performs only the writes the
person confirms. Every write must be listed before confirmation."""

NEEDS = """\
# What a working project needs, in order

| Piece | Where | Who does it |
|---|---|---|
| Sign-in and a workspace | https://app.autop.dev (GitHub OAuth) | person |
| Three GitHub Apps installed on the **organisation** that owns the repos: *Autop ATC*, *Autop Coder*, *Autop Reviewer* | GitHub org settings, via the console's install links (Organisations page, in that order) | person (org owner) |
| A Projects v2 board **owned by that organisation** with a `Status` field holding `Todo`, `In Progress`, `Ready for Review`, `Blocked`, `Done` (a `Priority` field with `P0`-`P3` is optional, cosmetic) | GitHub, created from the Autop console's new-project wizard ("Create a board for me") or repaired from project settings | person in the console; or a person with `gh` plus the GitHub UI |
| A **control repo** in the same organisation holding the playbook (`AGENTS.md`), `specs/` and spec-kit (`.specify/`) | GitHub | created by the console (or by the person from the console's prefilled link); Autop fills it |
| Every product repo and the control repo covered by all three App installations | GitHub | person, from the console's per-App links (the Organisations coverage table, the project page) |
| `AGENTS.md` in every product repo: how to build, test and lint, the code-review focus | repo | Autop drafts it |
| Autop's labels in every repo (`autop`, `P0`-`P3`, `epic`, `human-task`, `needs-human`, `blocked-on-question`) | repo | the confirmed plan |
| A project in the console binding organisation + board + control repo + repos, with agent routes | console | person |
| At least one enrolled runner online, with ready repos and a usable coding CLI | the person's machine | person, with `autop runner setup` |
| A first project audit | runs once by itself after the repositories are prepared; again from project settings | Autop; a person for a rerun |
| A project profile `profile/<repo>.md` per product repo: branches, CI/CD, deploy targets, environments, services | control repo | `autop-onboard-project` |

Everything must live in one organisation the tenant owns; personal-account or
cross-organisation repositories and boards are not supported. Follow this
order: sign in -> Apps -> board -> control repository -> labels -> project and
routes -> runner -> smoke test. Report what is already done before proposing
any change."""

HANDOVER = """\
# Person-only hand-over

Explain every remaining person-only step and include the page that performs
it: the console Organisations page for Apps and coverage, project settings ->
Board for missing field options, the Runners page for enrollment, the project
form for projects and routes, and GitHub for repository transfers. Name the
missing Apps and Status options. Never perform these steps or handle their
tokens or logins. End with a small reversible smoke-test story after setup."""

DRAFTING = """\
# Drafting rules

- Draft a product `AGENTS.md` only from what its manifests, CI workflows,
  Makefile and README declare. Include exact build, test and lint commands,
  layout, conventions, and a `Code review focus` section. Never invent a
  command; include commands so the runner can verify them.
- `CLAUDE.md` is exactly the one-line import `@AGENTS.md`.
- Fill the control playbook from the supplied scaffold template and current
  facts. Derive its constitution from the product repositories' review focus.
- If spec-kit is absent, use `control_bootstrap`; do not bootstrap it when
  `.specify/scripts/bash/create-new-feature.sh` already exists.
- Propose only allow-listed files and one pull request per repository. Labels,
  files, and bootstrap writes happen only after console confirmation."""

OUTPUT = """\
# Output contract

Reply to the person in Markdown, followed by exactly one fenced `json` block
and nothing after it. The last block is the result; prose before it is `reply`.
Use `{"kind":"ask","choices":["..."],"provider_session":"..."}` to ask.
Choices are optional (at most 6, each at most 120 characters).

For a plan use `{"kind":"plan","writes":[...]}`. Writes have dense `index`
values from zero, `kind` (`labels`, `file`, `control_bootstrap`, or `repo`) and
`repo`.
A `file` has `path`, `content`, `replaces`, optional `commands` (at most 8
`{"name":"...","command":"..."}` pairs), and the first file for a repository
has `pr: {"title":"...","body":"..."}`. A `control_bootstrap` is only for the
control repository and has `files` containing exactly `AGENTS.md` and
`.specify/memory/constitution.md`, plus `pr`. File content is at most 64 KiB,
PR titles 1-120 characters, PR bodies 16 KiB, at most 6 files per repository,
and the complete result 512 KiB. Never include a token, secret, login detail,
or authenticated URL."""

DISCARDED = """\
# The last plan was discarded

Ask what should change. Do not produce the same plan again unchanged."""

CORRECTION = """\
Your setup result was rejected by the rule `{rule}`. Correct that rule and
return the terminal block only: exactly one fenced `json` block, with the reply
in its `reply` field and no text before or after it."""


def correction(rule: str) -> str:
    return CORRECTION.format(rule=rule)


def render(packet: Mapping[str, Any], *, clones: Mapping[str, str]) -> str:
    """Render only caller-supplied setup facts, templates, clones and transcript."""
    sections = [
        ROLE,
        NEEDS,
        _facts(packet.get("facts")),
        HANDOVER,
        DRAFTING + _templates(packet),
        _clones(packet, clones),
        _transcript(packet),
        OUTPUT,
    ]
    if _discarded(packet):
        sections.append(DISCARDED)
    return "\n\n".join(sections) + "\n"


def _facts(value: Any) -> str:
    lines = ["# Current setup facts (done / missing)", ""]

    def walk(item: Any, path: str) -> None:
        if isinstance(item, Mapping):
            if not item:
                lines.append(f"- [ ] missing: {path}")
            for key, child in item.items():
                walk(child, f"{path}.{key}" if path else str(key))
        elif isinstance(item, list):
            if not item:
                state = "done" if "missing" in path.lower() else "missing"
                mark = "x" if state == "done" else " "
                lines.append(f"- [{mark}] {state}: {path}: []")
            for index, child in enumerate(item):
                walk(child, f"{path}[{index}]")
        else:
            missing = _fact_missing(path, item)
            mark, state = (" ", "missing") if missing else ("x", "done")
            lines.append(f"- [{mark}] {state}: {path}: {json.dumps(item)}")

    walk(value if isinstance(value, Mapping) else {}, "")
    return "\n".join(lines)


def _fact_missing(path: str, value: Any) -> bool:
    """Interpret setup-fact leaves by their contract meaning, not truthiness."""
    lowered = path.lower()
    leaf = lowered.rsplit(".", 1)[-1]
    if any(word in lowered for word in ("missing", "error")):
        return bool(value)
    if leaf == "reason" or leaf == "paused_reason":
        return bool(value)
    if value is None:
        return True
    if leaf in {"closed", "archived"}:
        return value is True
    if leaf == "private":
        return False
    if leaf in {"owner", "ready", "serves_project"} or ".files." in lowered:
        return value is not True
    if leaf == "status":
        if lowered.startswith("runners["):
            return value != "online"
        if lowered.startswith("installations."):
            return value not in {"installed", "active"}
        if lowered == "project.status":
            return value != "active"
    if lowered.startswith("runners[") and (".login." in lowered or leaf == "login"):
        return value != "ok"
    return value is False


def _templates(packet: Mapping[str, Any]) -> str:
    scaffold = packet.get("scaffold")
    templates = scaffold.get("templates") if isinstance(scaffold, Mapping) else None
    if not isinstance(templates, Mapping):
        return "\n\n## Supplied control scaffold templates\n\n(none supplied)"
    parts = ["\n\n## Supplied control scaffold templates"]
    for path, content in templates.items():
        parts.append(f"### {path}\n\n```text\n{content}\n```")
    return "\n\n".join(parts)


def _repo_names(packet: Mapping[str, Any]) -> list[str]:
    values = packet.get("repos") or packet.get("repositories") or ()
    names = []
    for value in values:
        if isinstance(value, Mapping):
            value = value.get("full_name") or value.get("repo") or value.get("name")
        if value:
            names.append(str(value))
    control = packet.get("control")
    if isinstance(control, Mapping):
        control = control.get("full_name") or control.get("repo") or control.get("name")
    if control and str(control) not in names:
        names.append(str(control))
    return names


def _clones(packet: Mapping[str, Any], clones: Mapping[str, str]) -> str:
    folded = {str(name).lower(): path for name, path in clones.items()}
    lines = [
        "# Prepared clone paths",
        "",
        "Clones are read-only context. Use throwaway worktrees for commands; fetch,",
        "commit, and push nothing.",
    ]
    for name in _repo_names(packet):
        lines.append(f"- {name}: {folded.get(name.lower()) or 'not prepared'}")
    return "\n".join(lines)


def _transcript(packet: Mapping[str, Any]) -> str:
    parts = ["# Conversation transcript (roles preserved)"]
    for message in packet.get("transcript") or ():
        if isinstance(message, Mapping):
            parts.append(
                f"## {message.get('role') or 'unknown'}\n\n{message.get('content') or ''}"
            )
    return "\n\n".join(parts)


def _discarded(packet: Mapping[str, Any]) -> bool:
    if packet.get("discarded_plan") is True:
        return True
    transcript = packet.get("transcript") or ()
    last = transcript[-1] if transcript else None
    return bool(
        isinstance(last, Mapping)
        and last.get("role") == "plane"
        and "plan discarded" in str(last.get("content") or "").lower()
    )
