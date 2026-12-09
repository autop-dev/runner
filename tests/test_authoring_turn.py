"""Spec 042 US5: the authoring prompt and the turn-result parser (S5.1-S5.5)."""

from __future__ import annotations

import copy
import json
import re
import time

import pytest

from autop_runner.executor import authoring_prompt, authoring_turn
from autop_runner.executor.authoring_prompt import CORRECTION, correction, render
from autop_runner.executor.authoring_turn import parse, split

CONTROL = "acme/control"
REPOS = {"acme/api", "acme/web"}
SHA = "a" * 40

PACKET = {
    "session_id": "s1",
    "org": "acme",
    "board": 7,
    "control": {"full_name": CONTROL, "default_branch": "main", "private": True},
    "repositories": [
        {"full_name": "acme/api", "default_branch": "main", "private": True},
        {"full_name": "acme/web", "default_branch": "trunk", "private": False},
    ],
    "prompt_append": "Prefer small stories.",
    "authoring_branch": "authoring/s1",
    "transcript": [{"role": "person", "content": "Add CSV export to reports."}],
}


def _story(index, repo="acme/api", **extra):
    return {
        "index": index,
        "kind": "story",
        "repo": repo,
        "title": f"Story {index}",
        "body": "## Size budget\nupper bound <= 120",
        "priority": "P2",
        "spec_anchor": f"user-story-{index}",
        "parent": 0,
        "blocked_by": [],
        "integration_branch": "epic/042-csv",
        "size_upper_bound": 120,
        "verification_minutes": None,
        **extra,
    }


def _proposal():
    epic = {
        "index": 0,
        "kind": "epic",
        "repo": CONTROL,
        "title": "CSV export",
        "body": "Epic body",
        "priority": "P1",
        "spec_anchor": "user-story-1",
        "integration_branch": "epic/042-csv",
    }
    return {
        "kind": "propose",
        "spec": {"sha": SHA, "path": "specs/042-csv/spec.md"},
        "proposal": [epic, _story(1), _story(2, "acme/web", blocked_by=[1])],
    }


def _text(result, prose="Here is the plan."):
    return f"{prose}\n\n```json\n{json.dumps(result, ensure_ascii=False)}\n```\n"


def _parse(result, prose="Here is the plan."):
    return parse(_text(result, prose), repos=REPOS, control=CONTROL)


# S5.1, S5.5 -----------------------------------------------------------------

MARKERS = [
    "# Role",  # role and hard rules
    "never run\n  `autop issue add`, `gh issue create`",
    "Infer first, ask only when ambiguous",
    "Ask at most 4\nrelated questions per turn",
    "at most 300 changed lines",
    "At most 12 tasks per story",
    "one level of\n  sub-issues",
    "2 to 100 stories per epic",
    "Issue bodies",
    "git fetch origin",
    "create-new-feature.sh --number NNN",
    "/speckit.clarify`: its questions become your chat questions",
    "/speckit.plan",
    "/speckit.tasks",
    "/speckit.analyze",
    "/speckit.checklist autop readiness",
    "git push origin HEAD:refs/heads/authoring/s1",
    "The spec must be pushed before you propose",
    "no `.specify/` directory",
    "# Project facts",
    "Organisation: acme",
    "Board: 7",
    "Control repository: acme/control (default branch main)",
    "acme/api (default branch main, private): /repos/acme/api",
    "acme/web (default branch trunk, public): not prepared on this runner",
    "# Project instructions\n\nPrefer small stories.",
    "# Conversation so far",
    "## person\n\nAdd CSV export to reports.",
    "# Output contract",
    "exactly\none fenced `json` block",
]


def _in_order(text, markers):
    at = 0
    for marker in markers:
        found = text.find(marker, at)
        assert found >= 0, marker
        at = found + len(marker)


def test_first_turn_prompt_has_every_section_in_order():
    text = render(PACKET, worktree="/wt/s1", clones={"acme/api": "/repos/acme/api"})

    _in_order(text, MARKERS)
    assert "/wt/s1" in text
    assert "discarded" not in text


def test_mid_conversation_prompt_renders_roles_and_discarded_instruction():
    packet = copy.deepcopy(PACKET)
    packet["transcript"] += [
        {"role": "assistant", "content": "Which format?"},
        {"role": "person", "content": "CSV."},
        {"role": "plane", "content": "Proposal discarded."},
    ]
    packet["transcript_truncated"] = True
    packet["discarded_proposal"] = True

    text = render(packet, clones={"acme/api": "/repos/acme/api"})

    _in_order(text, MARKERS[:-2])
    _in_order(
        text,
        [
            "oldest messages were dropped",
            "## assistant\n\nWhich format?",
            "## person\n\nCSV.",
            "## plane\n\nProposal discarded.",
            "# Output contract",
            "Do not propose it again unchanged",
            "ask what to change",
        ],
    )


def test_discarded_instruction_follows_a_trailing_plane_discard_message():
    packet = {
        **PACKET,
        "transcript": [{"role": "plane", "content": "Proposal discarded"}],
    }
    assert authoring_prompt.DISCARDED in render(packet)
    packet["transcript"].append({"role": "person", "content": "Smaller, please."})
    assert authoring_prompt.DISCARDED not in render(packet)


def test_prompt_is_a_pure_function_of_the_packet(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ghp_" + "x" * 36)
    text = render(PACKET)
    assert "ghp_" not in text
    assert render(PACKET) == text


def test_prompt_states_the_skill_thresholds():
    text = render(PACKET)
    for fact in ("300", "12 tasks", "100 stories", "one level", "P0-P3"):
        assert fact in text


def test_prompt_states_the_body_shapes_and_ceilings():
    text = render(PACKET)
    for fact in (
        "## What changes",
        "## Done when",
        "## Stories",
        "derived",
        "4,096",
        "6,144",
        "at most 300 changed lines",
        "At most 12 tasks per story",
        "2 to 100 stories per epic",
        "## Human intervention",
        "## Size budget",
        "upper bound <= N changed code lines (estimate in tasks.md)",
        "bodies at most 4,096 bytes (6,144 for an epic)",
    ):
        assert fact in text, fact
    assert "verified likely files" not in text
    assert "Given/When/Then scenarios" not in text


def test_prompt_states_what_the_plane_validates():
    # control@77ee733 contracts/turn-result.md: anchors, budgets, epic branch.
    text = " ".join(render(PACKET).split())
    for fact in (
        '<a id="user-story-N"></a>',
        "Every story and standalone body carries a `## Size budget` section whose only line",
        "`upper bound <= N changed code lines (estimate in tasks.md)`",
        "the spec's directory name",
        "`owner/repo#N` in the project's organisation",
        '"spec_anchor": "user-story-N" (null only without a spec)',
        "(stories and standalone items)",
        "on one line",
    ):
        assert fact in text, fact


def test_prompt_files_deploy_time_human_steps_as_epic_blockers():
    # control C79 (mail-web#1388): a migration filed as a sub-issue
    # kept the epic's release PR from ever opening.
    text = " ".join(render(PACKET).split())
    for fact in (
        "a `standalone` item with no `parent` and `upper bound <= 0`",
        "the epic lists its index in `blocked_by`",
    ):
        assert fact in text, fact


# S5.2 -----------------------------------------------------------------------


def test_prose_after_the_block_stays_in_the_reply():
    text = _text({"kind": "ask"}, prose="Before.") + "\nAfter."
    result, error, _ = parse(text, repos=REPOS, control=CONTROL)
    assert error is None and result["reply"] == "Before.\n\nAfter."


def test_nulls_mean_absent_and_repo_case_is_normalised():
    raw = _proposal()
    raw["proposal"][0].update(size_upper_bound=None, blocked_by=None)
    raw["proposal"][1]["repo"] = "Acme/API"
    result, error, _ = _parse(raw)
    assert error is None
    assert result["proposal"][0]["blocked_by"] == []
    assert "size_upper_bound" not in result["proposal"][0]
    assert result["proposal"][1]["repo"] == "acme/api"


def test_non_ascii_text_is_measured_in_utf8():
    raw = _proposal()
    raw["proposal"] = raw["proposal"][:1] + [
        _story(i, body="界" * (19 * 1024) + "\n## Size budget\nupper bound <= 120")
        for i in range(1, 6)
    ]  # ~285 KiB of UTF-8, ~570 KiB if escaped
    assert _parse(raw)[1] is None


def test_unknown_key_warnings_are_capped_and_count_the_rest():
    raw = {"kind": "ask", **{f"k{i}": i for i in range(500)}}
    warnings = _parse(raw)[2]
    assert len(warnings) == authoring_turn.MAX_WARNINGS + 1
    assert warnings[-1] == "dropped 450 more unknown keys"


def test_deep_nesting_below_the_size_cap_is_invalid_json():
    block = '{"kind": "ask", "x": ' + "[" * 100_000 + "]" * 100_000 + "}"
    assert len(block.encode()) < authoring_turn.MAX_TOTAL_BYTES
    assert _parse_raw(block)[1] == "invalid_json"


def test_split_takes_the_last_json_block():
    text = 'Intro\n```json\n{"a": 1}\n```\nMore\n```json\n{"b": 2}\n```\n'
    reply, block = split(text)
    assert json.loads(block) == {"b": 2}
    assert reply.endswith("More")
    assert split("no block") == ("no block", None)


def test_valid_ask():
    result, error, warnings = _parse(
        {"kind": "ask", "choices": ["CSV", "XLSX"], "provider_session": "sess-1"},
        prose="Which **format**?",
    )
    assert error is None and warnings == []
    assert result == {
        "kind": "ask",
        "reply": "Which **format**?",
        "choices": ["CSV", "XLSX"],
        "provider_session": "sess-1",
    }


def test_ask_reply_may_live_in_the_block_when_no_prose():
    result, error, _ = parse(
        '```json\n{"kind": "ask", "reply": "Which one?"}\n```',
        repos=REPOS,
        control=CONTROL,
    )
    assert error is None and result["reply"] == "Which one?"


def test_valid_propose_with_prose_around_the_block():
    text = 'Before.\n```json\n{"x": 1}\n```\nPlan below.\n' + _text(_proposal())
    result, error, warnings = parse(text, repos=REPOS, control=CONTROL)
    assert error is None and warnings == []
    assert result["kind"] == "propose"
    assert result["spec"] == {"sha": SHA, "path": "specs/042-csv/spec.md"}
    assert [item["kind"] for item in result["proposal"]] == ["epic", "story", "story"]
    assert result["proposal"][2]["blocked_by"] == [1]
    assert "Plan below." in result["reply"] and "```json" in result["reply"]


def test_unknown_keys_are_dropped_with_warnings():
    raw = _proposal()
    raw["mood"] = "great"
    raw["spec"]["extra"] = 1
    raw["proposal"][1]["labels"] = ["x"]
    result, error, warnings = _parse(raw)
    assert error is None
    assert "mood" not in result and "extra" not in result["spec"]
    assert "labels" not in result["proposal"][1]
    assert warnings == [
        "dropped unknown key mood",
        "dropped unknown key items[1].labels",
        "dropped unknown key spec.extra",
    ]


@pytest.mark.parametrize("assignees", [["bob", "carol"], [], ["@bob"]])
def test_item_assignees_are_kept(assignees):
    raw = _proposal()
    raw["proposal"][1]["assignees"] = assignees

    result, error, warnings = _parse(raw)

    assert error is None
    assert result["proposal"][1]["assignees"] == assignees
    assert not any("assignees" in warning for warning in warnings)


@pytest.mark.parametrize(
    "assignees",
    [
        "bob",
        ["bob"] * 11,
        [1],
        [""],
        ["a" * 40],
        ["bad login"],
        ["acme/team"],
        ["bob-"],
        ["bob--carol"],
        ["filer"],
        ["@filer"],
    ],
)
def test_malformed_item_assignees_fail_bad_assignee(assignees):
    raw = _proposal()
    raw["proposal"][1]["assignees"] = assignees

    result, error, _ = _parse(raw)

    assert result is None
    assert error == "items[1]: bad_assignee"
    assert "`items[1]: bad_assignee`" in correction(error)


def test_ask_drops_a_proposal_with_a_warning():
    result, error, warnings = _parse({"kind": "ask", "proposal": []})
    assert error is None and "proposal" not in result
    assert warnings == ["dropped unknown key proposal"]


def test_no_spec_fallback_without_anchors():
    raw = {
        "kind": "propose",
        "proposal": [
            {
                "index": 0,
                "kind": "standalone",
                "repo": "acme/api",
                "title": "Fix it",
                "body": "## Acceptance criteria\n- x\n\n## Size budget\nupper bound <= 40",
                "priority": "P3",
                "spec_anchor": None,
                "human": True,
                "size_upper_bound": 40,
            }
        ],
    }
    result, error, _ = _parse(raw)
    assert error is None and "spec" not in result
    assert result["proposal"][0]["human"] is True


# S5.3 -----------------------------------------------------------------------


def _mutated(mutate):
    raw = _proposal()
    mutate(raw)
    return raw


def _set(path, value):
    def mutate(raw):
        target = raw
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return mutate


def _drop_story(raw):
    del raw["proposal"][2]
    raw["proposal"][1]["blocked_by"] = []


def _hundred_and_one_stories(raw):
    raw["proposal"] = raw["proposal"][:1] + [_story(i) for i in range(1, 102)]


def _no_epic_branch(raw):
    del raw["proposal"][0]["integration_branch"]


def _other_epic_branch(raw):  # consistent, but not the spec's `epic/042-csv`
    for item in raw["proposal"]:
        item["integration_branch"] = "epic/043-csv"


@pytest.mark.parametrize(
    "mutate, rule",
    [
        (_set(["kind"], "file"), "unknown_kind"),
        (_set(["proposal", 2, "repo"], "other/repo"), "items[2]: repo_outside_project"),
        (_set(["proposal", 1, "priority"], "P4"), "items[1]: priority"),
        (_drop_story, "items[0]: children_count"),
        (_hundred_and_one_stories, "proposal_invalid"),  # 102 items > 101
        (_set(["spec", "sha"], "abc123"), "spec_sha"),
        (_set(["spec", "path"], "docs/spec.md"), "spec_path"),
        (_set(["spec", "path"], "specs/../x/spec.md"), "spec_path"),
        (_set(["proposal", 1, "size_upper_bound"], 301), "items[1]: size_over_300"),
        (
            _set(["proposal", 1, "body"], "x" * (60 * 1024 + 1)),
            "items[1]: body_too_large",
        ),
        (_set(["proposal", 1, "kind"], "task"), "items[1]: kind"),
        (_set(["proposal", 1, "index"], 5), "items[1]: index"),
        (_set(["proposal", 1, "title"], ""), "items[1]: title"),
        (_set(["proposal", 1, "parent"], 2), "items[1]: parent"),
        (_set(["proposal", 1, "blocked_by"], [9]), "items[1]: blocked_by"),
        (_set(["proposal", 1, "blocked_by"], [2]), "blocked_by_cycle"),
        (_set(["proposal", 1, "human"], "yes"), "items[1]: human"),
        (_set(["proposal", 1, "spec_anchor"], "story-1"), "items[1]: spec_anchor"),
        (
            _set(["proposal", 1, "integration_branch"], "main"),
            "items[1]: integration_branch",
        ),
        (
            _set(["proposal", 1, "verification_minutes"], "10"),
            "items[1]: verification_minutes",
        ),
        (_set(["proposal"], []), "proposal_invalid"),
        (_set(["proposal", 1, "index"], 1.0), "items[1]: index"),
        (_set(["proposal", 1, "blocked_by"], 0), "items[1]: blocked_by"),
        (
            _set(["proposal", 1, "integration_branch"], "epic/042-other"),
            "items[1]: integration_branch",
        ),
        (_set(["spec", "path"], "specs/a/b/"), "spec_path"),
        (
            _set(["proposal", 1, "integration_branch"], "epic/..lock"),
            "items[1]: integration_branch",
        ),
        (_set(["proposal", 1, "title"], " " * 200 + "T"), "items[1]: title"),
        (lambda raw: raw.pop("spec"), "spec_missing"),
        (_set(["choices"], ["a"] * 7), "choices_too_many"),
        # control@77ee733 contracts/turn-result.md, as the plane validates it
        (_set(["proposal", 2, "spec_anchor"], None), "items[2]: anchor_missing"),
        (_set(["proposal", 1, "spec_anchor"], "user-story-0"), "items[1]: spec_anchor"),
        (_no_epic_branch, "items[0]: integration_branch"),
        (_other_epic_branch, "items[0]: integration_branch"),
        (
            _set(["proposal", 0, "integration_branch"], "epic/csv"),
            "items[0]: integration_branch",
        ),
        (_set(["proposal", 1, "body"], "No budget."), "items[1]: size_budget_missing"),
        (
            _set(["proposal", 1, "body"], "## Size budget\nupper bound <= 90"),
            "items[1]: size_budget_missing",
        ),
        (
            _set(["proposal", 1, "size_upper_bound"], None),
            "items[1]: size_budget_missing",
        ),
        (_set(["proposal", 1, "title"], "Two\nlines"), "items[1]: title"),
        (_set(["spec", "sha"], "A" * 40), "spec_sha"),
        (_set(["spec", "path"], "specs/042-csv/plan.md"), "spec_path"),
        (_set(["spec", "path"], "specs/a/b/spec.md"), "spec_path"),
        (_set(["spec", "path"], "specs/a..b/spec.md"), "spec_path"),
        (_set(["proposal", 1, "blocked_by"], ["acme/api#0"]), "items[1]: blocked_by"),
        (_set(["choices"], ["x" * 121]), "choices_invalid"),
        (
            _set(
                ["proposal", 1, "body"],
                "## Size budget\nupper bound <= 120\ntoken ghp_" + "A" * 36,
            ),
            "redaction_would_alter",
        ),
    ],
)
def test_invalid_results_name_the_rule(mutate, rule):
    raw = _mutated(mutate)
    result, error, _ = _parse(raw)
    assert result is None
    assert error == rule


def test_no_terminal_block():
    assert parse("Just prose.", repos=REPOS, control=CONTROL)[:2] == (
        None,
        "no_terminal_block",
    )


def test_invalid_json_and_non_object():
    assert _parse_raw("{nope")[1] == "invalid_json"
    assert _parse_raw("[1]")[1] == "not_an_object"


def _parse_raw(block):
    return parse(f"Hi\n```json\n{block}\n```", repos=REPOS, control=CONTROL)


def test_total_above_512_kib():
    raw = _proposal()
    raw["proposal"] = raw["proposal"][:1] + [
        _story(i, body="y" * (50 * 1024)) for i in range(1, 12)
    ]
    assert _parse(raw)[:2] == (None, "total_too_large")


def test_token_in_the_reply_is_rejected_not_masked():
    leaked = "see sk-ant-" + "b" * 30
    assert _parse({"kind": "ask"}, prose=leaked)[:2] == (None, "redaction_would_alter")


def test_empty_reply():
    assert _parse_raw('{"kind": "ask"}')[1] is None
    assert (
        parse('```json\n{"kind": "ask"}\n```', repos=REPOS, control=CONTROL)[1]
        == "reply_empty"
    )


def test_story_without_epic_parent_is_refused():
    raw = _proposal()
    raw["proposal"] = [_story(0, parent=None, spec_anchor=None)]
    raw.pop("spec")
    assert _parse(raw)[1] == "items[0]: parent"


def test_external_blocker_reference_is_accepted():
    raw = _proposal()
    raw["proposal"][1]["blocked_by"] = ["acme/api#12"]
    result, error, _ = _parse(raw)
    assert error is None and result["proposal"][1]["blocked_by"] == ["acme/api#12"]


def test_a_blocker_outside_the_organisation_is_refused():
    raw = _proposal()
    raw["proposal"][1]["blocked_by"] = ["Acme/api#12"]
    text = _text(raw)
    assert parse(text, repos=REPOS, control=CONTROL, org="acme")[1] is None
    raw["proposal"][1]["blocked_by"] = ["other/api#12"]
    text = _text(raw)
    assert parse(text, repos=REPOS, control=CONTROL, org="acme")[1] == (
        "items[1]: blocked_by"
    )
    # A packet without an org allows no reference, as the plane does.
    assert parse(text, repos=REPOS, control=CONTROL, org="")[1] == (
        "items[1]: blocked_by"
    )


def test_a_nul_is_refused_and_an_epics_size_fields_are_dropped():
    raw = _proposal()
    raw["proposal"][0].update(size_upper_bound=900, verification_minutes="x")
    result, error, _ = _parse(raw)
    assert error is None
    assert "size_upper_bound" not in result["proposal"][0]
    assert "verification_minutes" not in result["proposal"][0]
    assert _parse({"kind": "ask", "choices": ["a\x00"]})[1] == "invalid_json"


def test_a_story_may_leave_out_the_epics_branch():
    # turn-result.md's own example: the branch is on the epic only.
    raw = _proposal()
    for story in raw["proposal"][1:]:
        del story["integration_branch"]
    raw["proposal"][2]["human"] = True
    result, error, _ = _parse(raw)
    assert error is None
    assert "integration_branch" not in result["proposal"][1]


def test_a_spec_numbered_past_999_keeps_its_branch():
    # spec-kit keeps counting past 999; `epic/2030-<slug>` is a valid branch,
    # while a two-digit number is still refused.
    raw = _proposal()
    raw["spec"]["path"] = "specs/2030-csv/spec.md"
    for item in raw["proposal"]:
        item["integration_branch"] = "epic/2030-csv"
    result, error, _ = _parse(raw)
    assert error is None
    assert result["proposal"][0]["integration_branch"] == "epic/2030-csv"
    raw["proposal"][0]["integration_branch"] = "epic/42-csv"
    _, error, _ = _parse(raw)
    assert error is not None and "integration_branch" in error


def test_a_standalone_item_carries_its_size_budget():
    raw = {
        "kind": "propose",
        "proposal": [
            {
                "index": 0,
                "kind": "standalone",
                "repo": "acme/api",
                "title": "Fix it",
                "body": "## Size budget\n- api.py: 10-20\n\nupper bound <= 20\n\n## Notes",
                "priority": "P3",
                "spec_anchor": None,
                "size_upper_bound": 20,
            }
        ],
    }
    result, error, _ = _parse(raw)
    assert error is None
    assert result["proposal"][0]["size_upper_bound"] == 20
    assert result["proposal"][0]["verification_minutes"] is None
    del raw["proposal"][0]["size_upper_bound"]
    assert _parse(raw)[1] == "items[0]: size_budget_missing"


def test_bool_is_not_an_integer():
    raw = _proposal()
    raw["proposal"][1]["size_upper_bound"] = True
    assert _parse(raw)[1] == "items[1]: size_upper_bound"


# S5.4 -----------------------------------------------------------------------


def test_block_only_correction_carries_its_reply():
    block = json.dumps({**_proposal(), "reply": "Revised plan."})
    result, error, _ = parse(f"```json\n{block}\n```", repos=REPOS, control=CONTROL)
    assert error is None and result["reply"] == "Revised plan."
    assert '"reply"' in correction("x")


def test_missing_authoring_branch_falls_back_to_the_session_branch():
    packet = {k: v for k, v in PACKET.items() if k != "authoring_branch"}
    assert "git push origin HEAD:refs/heads/authoring/s1" in render(packet)


def test_exact_secrets_are_rejected_and_empty_control_allows_nothing():
    raw = {"kind": "ask"}
    text = _text(raw, prose="token plainsecret123")
    assert (
        parse(text, repos=REPOS, control=CONTROL, extra=("plainsecret123",))[1]
        == "redaction_would_alter"
    )
    story = _proposal()
    story["proposal"][0]["repo"] = ""
    assert parse(_text(story), repos=REPOS, control="")[1] == (
        "items[0]: repo_outside_project"
    )


def test_repeated_unclosed_fences_are_scanned_in_linear_time():
    text = "```json\n" * (authoring_turn.MAX_TEXT_CHARS // 8)
    assert len(text) <= authoring_turn.MAX_TEXT_CHARS
    started = time.monotonic()
    assert parse(text, repos=REPOS, control=CONTROL)[1] == "no_terminal_block"
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    "text",
    [
        '```json\n{"a": 1}\n```',
        '```json\n```\n```json\n{"b": 2}\n```  \nafter',
        '   ```  json \r\n{"a": 1}\r\n   ```\t\r\n',
        '    ```json\n{"a": 1}\n```\n',
        '```json\n```json\n{"a": 1}\n```\n```json\n```\n',
        '```jsonx\n{"a": 1}\n```\n',
        "```json",
        '```json\n{"a": 1}\n```x\n```\n',
    ],
)
def test_fence_scan_matches_the_multiline_regex(text):
    fence = re.compile(
        r"^ {0,3}```[ \t]*json[ \t]*\r?\n(.*?)^ {0,3}```[ \t]*\r?$",
        re.MULTILINE | re.DOTALL,
    )
    matches = list(fence.finditer(text))
    want = (
        (matches[-1].start(), *matches[-1].span(1), matches[-1].end())
        if matches
        else None
    )
    assert authoring_turn._last_fence(text) == want


def test_uppercase_spec_sha_is_refused():
    # turn-result.md: 40 lowercase hex, as the plane checks it.
    raw = _proposal()
    raw["spec"]["sha"] = "ABCDEF0123" * 4
    assert _parse(raw)[:2] == (None, "spec_sha")


def test_null_choices_and_human_are_absent_and_crlf_fences_parse():
    text = 'Hi\r\n```json\r\n{"kind": "ask", "choices": null}\r\n```\r\n'
    result, error, _ = parse(text, repos=REPOS, control=CONTROL)
    assert error is None and "choices" not in result
    raw = _proposal()
    raw["proposal"][1]["human"] = None
    assert _parse(raw)[1] is None


def test_branchless_packet_is_refused_and_clone_paths_match_any_case():
    packet = {k: v for k, v in PACKET.items() if k != "authoring_branch"}
    packet["session_id"] = None
    with pytest.raises(ValueError):
        render(packet)
    assert "/r/api" in render(PACKET, clones={"ACME/api": "/r/api"})


def test_hostile_outputs_return_a_rule_not_a_crash():
    surrogate = '```json\n{"kind": "ask", "reply": "\\ud800"}\n```'
    assert parse(surrogate, repos=REPOS, control=CONTROL)[1] == "invalid_json"
    example = '```json\n{"kind": "ask"}\n```\n'
    assert (
        parse(
            "Like:\n" + example + 'Now:\n```json\n{"kind"', repos=REPOS, control=CONTROL
        )[1]
        == "no_terminal_block"
    )
    assert parse("x" * (2 * 1024 * 1024), repos=REPOS, control=CONTROL)[1] == (
        "total_too_large"
    )


def test_warnings_never_carry_a_secret_key():
    raw = {"kind": "ask", "plainsecret123": 1}
    _, _, warnings = parse(
        _text(raw), repos=REPOS, control=CONTROL, extra=("plainsecret123",)
    )
    assert warnings == ["dropped unknown key [redacted]"]


def test_warnings_never_carry_a_long_secret_key_prefix():
    secret = "s3cr3t" * 20  # longer than any warning
    raw = {"kind": "ask", "x" + secret: 1}
    _, _, warnings = parse(_text(raw), repos=REPOS, control=CONTROL, extra=(secret,))
    assert warnings == ["dropped unknown key x[redacted]"]
    assert "s3cr3t" not in warnings[0]


def test_zero_bound_and_non_story_null_minutes():
    raw = _proposal()
    raw["proposal"][1].update(size_upper_bound=0, body="## Size budget\nupper bound 0")
    raw["proposal"][0]["verification_minutes"] = None
    result, error, _ = _parse(raw)
    assert error is None and "verification_minutes" not in result["proposal"][0]


def test_correction_names_the_rule_and_asks_for_the_block_only():
    text = correction("items[1]: size_over_300")
    assert "`items[1]: size_over_300`" in text
    assert "terminal block only" in text
    assert "spec anchor is added to\nspec.md, committed and pushed" in text
    assert "{rule}" in CORRECTION
    assert authoring_turn.MAX_SIZE_UPPER_BOUND == 300
