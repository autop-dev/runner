"""Spec 044 US3: setup prompt and write-plan validation (S3.1-S3.5)."""

from __future__ import annotations

import copy
import json
import threading

import pytest

from autop_runner.executor import setup, setup_prompt, setup_turn

CONTROL = "acme/control"
REPOS = {"acme/api", "acme/web"}
FACTS = {
    "organisation": {"login": "acme", "owner": True},
    "installations": {"atc": {"status": "installed"}, "coder": None, "reviewer": None},
    "board": {"ready": False, "missing_options": ["Blocked"]},
    "control_repo": {
        "name": CONTROL,
        "files": {
            "AGENTS.md": False,
            ".specify/scripts/bash/create-new-feature.sh": False,
        },
    },
    "repositories": [
        {
            "name": "acme/api",
            "files": {"AGENTS.md": False, "CLAUDE.md": False},
            "missing_labels": ["autop"],
        },
        {
            "name": "acme/web",
            "files": {"AGENTS.md": True, "CLAUDE.md": False},
            "missing_labels": [],
        },
    ],
}
PACKET = {
    "repos": sorted(REPOS),
    "control": CONTROL,
    "facts": FACTS,
    "scaffold": {
        "templates": {
            "AGENTS.md": "Organisation: {{ organisation }}",
            ".specify/memory/constitution.md": "# Constitution",
        }
    },
    "transcript": [{"role": "person", "content": "Set up this project."}],
}


def _pr():
    return {"title": "Add Autop guidance", "body": "Prepared by the setup chat."}


def _file(index=0, repo="acme/api", path="AGENTS.md", **extra):
    value = {
        "index": index,
        "kind": "file",
        "repo": repo,
        "path": path,
        "content": "# Guide\n",
        "replaces": False,
        "commands": [{"name": "tests", "command": "pytest -q"}],
        "pr": _pr(),
    }
    value.update(extra)
    return value


def _plan(writes=None):
    return {"kind": "plan", "writes": [_file()] if writes is None else writes}


def _text(value, prose="Here is the setup plan."):
    return f"{prose}\n```json\n{json.dumps(value)}\n```\n"


def _parse(value, prose="Here is the setup plan.", facts=FACTS):
    return setup_turn.parse(
        _text(value, prose), repos=REPOS, control=CONTROL, facts=facts
    )


def _in_order(text, markers):
    at = 0
    for marker in markers:
        found = text.find(marker, at)
        assert found >= 0, marker
        at = found + len(marker)


def test_prompt_has_every_section_and_skill_guardrail_in_order():
    text = setup_prompt.render(PACKET, clones={"acme/api": "/repos/api"})
    _in_order(
        text,
        [
            "# Role and hard rules",
            "install a GitHub App",
            "# What a working project needs, in order",
            "Sign-in and a workspace",
            "Three GitHub Apps",
            "Projects v2 board",
            "**control repo**",
            "Autop's labels",
            "A project in the console",
            "enrolled runner",
            "smoke test",
            "# Current setup facts",
            "missing: installations.coder",
            'missing: board.missing_options[0]: "Blocked"',
            "missing: control_repo.files.AGENTS.md",
            'missing: repositories[0].missing_labels[0]: "autop"',
            "# Person-only hand-over",
            "Organisations page",
            "project settings ->\nBoard",
            "Runners page",
            "project\nform",
            "GitHub for repository transfers",
            "# Drafting rules",
            "manifests, CI workflows",
            "one-line import `@AGENTS.md`",
            "Supplied control scaffold templates",
            "Organisation: {{ organisation }}",
            "# Prepared clone paths",
            "read-only context",
            "acme/api: /repos/api",
            "acme/web: not prepared",
            "# Conversation transcript",
            "## person",
            "# Output contract",
            "exactly one fenced `json` block",
        ],
    )
    assert setup_prompt.DISCARDED not in text


def test_prompt_checklist_uses_fact_meaning_for_readiness():
    packet = copy.deepcopy(PACKET)
    packet["facts"]["board"]["closed"] = False
    packet["facts"]["runners"] = [{"status": "offline", "login": {"claude": "failed"}}]
    text = setup_prompt.render(packet, clones={})
    assert 'done: organisation.login: "acme"' in text
    assert "done: board.closed: false" in text
    assert 'missing: runners[0].status: "offline"' in text
    assert 'missing: runners[0].login.claude: "failed"' in text


def test_prompt_checklist_marks_healthy_project_with_no_pause_reason_done():
    packet = copy.deepcopy(PACKET)
    packet["facts"]["project"] = {"status": "active", "paused_reason": None}
    text = setup_prompt.render(packet, clones={})
    assert 'done: project.status: "active"' in text
    assert "done: project.paused_reason: null" in text
    assert "missing: project." not in text


def test_discarded_instruction_only_for_flag_or_trailing_plane_message():
    packet = copy.deepcopy(PACKET)
    packet["discarded_plan"] = True
    assert setup_prompt.DISCARDED in setup_prompt.render(packet, clones={})
    packet.pop("discarded_plan")
    packet["transcript"].append({"role": "plane", "content": "plan discarded"})
    assert setup_prompt.DISCARDED in setup_prompt.render(packet, clones={})
    packet["transcript"].append({"role": "person", "content": "Make it smaller."})
    assert setup_prompt.DISCARDED not in setup_prompt.render(packet, clones={})


def test_correction_names_rule_and_requests_terminal_block_only():
    text = setup_prompt.correction("writes[0]: path_not_allowed")
    assert "writes[0]: path_not_allowed" in text
    assert "terminal block only" in text


def test_valid_ask_and_reply_in_block():
    result, error, warnings = _parse(
        {"kind": "ask", "choices": ["Yes", "No"], "provider_session": "s1"},
        "Should I draft both files?",
    )
    assert error is None and warnings == []
    assert result == {
        "kind": "ask",
        "reply": "Should I draft both files?",
        "choices": ["Yes", "No"],
        "provider_session": "s1",
    }
    result, error, _ = _parse({"kind": "ask", "reply": "Which one?"}, "")
    assert error is None and result["reply"] == "Which one?"


def test_valid_plan_uses_only_prose_before_last_block_and_drops_unknown_keys():
    raw = _plan()
    raw["extra"] = True
    raw["writes"][0]["mood"] = "careful"
    raw["writes"][0]["pr"]["other"] = 1
    text = 'Example:\n```json\n{"kind":"ask"}\n```\n' + _text(raw) + "After."
    result, error, warnings = setup_turn.parse(
        text, repos=REPOS, control=CONTROL, facts=FACTS
    )
    assert error is None and result["reply"].endswith("Here is the setup plan.")
    assert "After." not in result["reply"]
    assert "extra" not in result and "mood" not in result["writes"][0]
    assert warnings == [
        "dropped unknown key extra",
        "dropped unknown key writes[0].mood",
        "dropped unknown key writes[0].pr.other",
    ]


def test_valid_plan_accepts_repository_write_kind():
    result, error, warnings = _parse(
        _plan(
            [
                {"index": 0, "kind": "repo", "repo": "acme/api"},
                _file(index=1),
            ]
        )
    )
    assert error is None and warnings == []
    assert result["writes"][0] == {
        "index": 0,
        "kind": "repo",
        "repo": "acme/api",
    }


@pytest.mark.parametrize(
    "extra",
    [
        {"ghp_" + "x" * 30: True},
        {"extra": {"credential": "ghp_" + "x" * 30}},
    ],
)
def test_secret_in_unknown_field_is_rejected_before_it_is_dropped(extra):
    result, error, warnings = _parse({"kind": "ask", **extra})
    assert result is None
    assert error == "redaction_would_alter"
    assert warnings == []


@pytest.mark.parametrize(
    ("value", "error"),
    [
        ({"kind": "other"}, "unknown_kind"),
        ({"kind": []}, "unknown_kind"),
        ({"kind": {}}, "unknown_kind"),
        ({"kind": "plan", "writes": []}, "writes_empty"),
        (_plan([{**_file(), "index": 1}]), "writes[0]: index"),
        (_plan([{**_file(), "kind": "other"}]), "writes[0]: kind"),
        (_plan([{**_file(), "kind": []}]), "writes[0]: kind"),
        (_plan([{**_file(), "kind": {}}]), "writes[0]: kind"),
        (_plan([{**_file(), "repo": "elsewhere/api"}]), "repo_outside_project"),
        (_plan([{**_file(), "path": "README.md"}]), "path_not_allowed"),
        (
            _plan(
                [
                    {
                        **_file(path="CLAUDE.md"),
                        "content": "See AGENTS.md",
                        "commands": [],
                    }
                ]
            ),
            "claude_import",
        ),
        (_plan([{**_file(), "content": "x" * (64 * 1024 + 1)}]), "file_too_large"),
        (
            _plan([{**_file(i), "pr": _pr() if i == 0 else None} for i in range(7)]),
            "files_too_many",
        ),
        (
            _plan(
                [
                    {"index": 0, "kind": "labels", "repo": "acme/api"},
                    {"index": 1, "kind": "labels", "repo": "acme/api"},
                ]
            ),
            "labels_duplicate",
        ),
        (_plan([{**_file(), "commands": None}]), "commands_missing"),
        (
            _plan([{**_file(), "commands": [{"name": "x", "command": "true"}] * 9}]),
            "commands_too_many",
        ),
        (
            _plan([{**_file(), "commands": [{"name": "x", "command": "a\nb"}]}]),
            "command_invalid",
        ),
        (
            _plan(
                [
                    {
                        **_file(),
                        "commands": [{"name": "x", "command": "x" * 201}],
                    }
                ]
            ),
            "command_invalid",
        ),
        (
            _plan([{key: val for key, val in _file().items() if key != "pr"}]),
            "pr_missing",
        ),
        (
            _plan(
                [
                    _file(),
                    {
                        **_file(
                            1,
                            path="CLAUDE.md",
                            content=setup_turn.CLAUDE_IMPORT,
                            commands=[],
                            pr=_pr(),
                        )
                    },
                ]
            ),
            "pr_duplicate",
        ),
        (_plan([{**_file(), "pr": {"title": "", "body": "x"}}]), "pr_title"),
        (
            _plan([{**_file(), "pr": {"title": "x" * 121, "body": "x"}}]),
            "pr_title",
        ),
        (
            _plan(
                [{**_file(), "pr": {"title": "Good", "body": "x" * (16 * 1024 + 1)}}]
            ),
            "pr_body_too_large",
        ),
        (_plan([{**_file(), "replaces": True}]), "replaces_mismatch"),
        (_plan([{**_file(), "content": "ghp_" + "x" * 30}]), "redaction_would_alter"),
    ],
)
def test_validation_errors(value, error):
    assert _parse(value)[1].endswith(error)


def test_no_terminal_block_and_invalid_json():
    assert (
        setup_turn.parse("plain", repos=REPOS, control=CONTROL, facts=FACTS)[1]
        == "no_terminal_block"
    )
    assert (
        setup_turn.parse(
            "reply\n```json\n{\n```", repos=REPOS, control=CONTROL, facts=FACTS
        )[1]
        == "invalid_json"
    )
    assert _parse({"kind": "ask"}, prose="")[1] == "reply_empty"


def test_choice_count_and_length_limits():
    assert _parse({"kind": "ask", "choices": ["x"] * 7})[1] == "choices_too_many"
    assert _parse({"kind": "ask", "choices": ["x" * 121]})[1] == "choices_invalid"


def test_control_bootstrap_rules():
    bootstrap = {
        "index": 0,
        "kind": "control_bootstrap",
        "repo": CONTROL,
        "files": {
            "AGENTS.md": "# Control\n",
            ".specify/memory/constitution.md": "# Constitution\n",
        },
        "pr": _pr(),
    }
    assert _parse(_plan([bootstrap]))[1] is None
    assert _parse(_plan([{**bootstrap, "repo": "acme/api"}]))[1].endswith(
        "bootstrap_repo"
    )
    broken = copy.deepcopy(bootstrap)
    broken["files"]["AGENTS.md"] = "{{ organisation }}"
    assert _parse(_plan([broken]))[1].endswith("bootstrap_files")
    missing = copy.deepcopy(bootstrap)
    missing["files"].pop("AGENTS.md")
    assert _parse(_plan([missing]))[1].endswith("bootstrap_files")
    extra = copy.deepcopy(bootstrap)
    extra["files"]["README.md"] = "# Extra\n"
    assert _parse(_plan([extra]))[1].endswith("bootstrap_files")
    assert (
        _parse(_plan([bootstrap, {**bootstrap, "index": 1}]))[1]
        == "bootstrap_duplicate"
    )
    facts = copy.deepcopy(FACTS)
    facts["control_repo"]["files"][".specify/scripts/bash/create-new-feature.sh"] = True
    assert _parse(_plan([bootstrap]), facts=facts)[1].endswith("bootstrap_not_needed")


def test_replaces_matches_existing_product_file():
    assert _parse(_plan([_file(repo="acme/web", replaces=True)]))[1] is None


@pytest.mark.parametrize(
    ("has_files", "files"),
    [(False, None), (True, None), (True, {"error": "forbidden"}), (True, {})],
)
def test_dependent_file_write_rejects_unknown_presence(has_files, files):
    facts = copy.deepcopy(FACTS)
    if not has_files:
        facts["repositories"][0].pop("files")
    else:
        facts["repositories"][0]["files"] = files
    assert _parse(_plan(), facts=facts)[1].endswith("replaces_mismatch")


@pytest.mark.parametrize(
    ("has_files", "files"),
    [(False, None), (True, None), (True, {"error": "forbidden"}), (True, {})],
)
def test_control_bootstrap_rejects_unknown_scaffold_presence(has_files, files):
    facts = copy.deepcopy(FACTS)
    if not has_files:
        facts["control_repo"].pop("files")
    else:
        facts["control_repo"]["files"] = files
    bootstrap = {
        "index": 0,
        "kind": "control_bootstrap",
        "repo": CONTROL,
        "files": {
            "AGENTS.md": "# Control\n",
            ".specify/memory/constitution.md": "# Constitution\n",
        },
        "pr": _pr(),
    }
    assert _parse(_plan([bootstrap]), facts=facts)[1].endswith("bootstrap_not_needed")


def test_file_and_total_size_caps_are_utf8_bytes():
    raw = _plan()
    raw["writes"][0]["content"] = "界" * (setup_turn.MAX_FILE_BYTES // 3 + 1)
    assert _parse(raw)[1].endswith("file_too_large")

    writes = []
    for repo in sorted(REPOS):
        for index in range(6):
            write = _file(len(writes), repo=repo, content="界" * 20_000)
            if index:
                write.pop("pr")
            writes.append(write)
    assert _parse(_plan(writes))[1] == "total_too_large"


@pytest.mark.parametrize("unit", ["x", "界", '"'])
@pytest.mark.parametrize(
    "name_bytes,accepted", [(52_200, True), (52_400, False), (60_000, False)]
)
def test_total_cap_reserves_verification_strings_and_metadata(
    unit, name_bytes, accepted
):
    # Five individually valid names fit in the agent block but nearly double
    # in size when the runner attaches its own verification records.
    unit_bytes = len(json.dumps(unit, ensure_ascii=False).encode()) - 2
    name = unit * (name_bytes // unit_bytes)
    raw = _plan([_file(commands=[{"name": name, "command": "true"}] * 5)])
    assert (
        len(json.dumps(raw, ensure_ascii=False).encode()) < setup_turn.MAX_TOTAL_BYTES
    )
    text = "Ready.\n```json\n" + json.dumps(raw, ensure_ascii=False) + "\n```"
    result, error, _ = setup_turn.parse(text, repos=REPOS, control=CONTROL, facts=FACTS)
    if not accepted:
        assert result is None
        assert error == "total_too_large"
        return

    assert error is None
    assert "verification" not in result["writes"][0]
    setup._verify(result, {}, {}, threading.Event())
    result["provider_session"] = "x" * setup_turn.MAX_SESSION_CHARS
    checks = result["writes"][0]["verification"]
    assert len(checks) == 5
    assert all(
        item["name"] == name and item["note"] == "not_prepared" for item in checks
    )
    size = len(json.dumps(result, ensure_ascii=False).encode())
    assert setup_turn.MAX_TOTAL_BYTES - 2048 < size <= setup_turn.MAX_TOTAL_BYTES
