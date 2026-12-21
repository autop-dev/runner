"""The authoring prompt's `inputs.json` example is a manifest implement
accepts (web#1464: an authored manifest of bare names stopped every story)."""

from __future__ import annotations

import builtins
import os
import re
import socket

import pytest

from autop_runner import protocol
from autop_runner.executor import authoring_prompt, spec_inputs

CONTRACT_RULES = """\
## 3. The three modes (**verbatim**)

- **careful**: an established product in production. Specify the smallest
  change that meets the request. No opportunistic refactoring, renaming,
  dependency upgrade or cleanup: name them under Out of scope. Every story
  states the behaviour it preserves and has at least one regression scenario
  for it. One concern per story, so each story can be released and reverted
  on its own. A risk the evidence does not settle is asked, not assumed.
- **lean**: the idea is not proven yet. The first story is the thinnest
  end-to-end slice that lets a person try the idea. Everything else goes to
  a `## Deferred` list in spec.md and is not filed. No configuration option,
  abstraction or generalisation beyond the slice. Scenarios cover the main
  path and the failures that would damage data or existing behaviour.
  plan.md says what to delete if the idea is dropped.
- **fast**: speed matters more than caution. Specify the whole requested
  scope in one spec; defer nothing unless the person says so. Split stories
  only as the sizing gate and repository boundaries require, and leave
  independent stories unblocked so they run in parallel. A detail that does
  not change the outcome is decided, recorded as an assumption and not asked.

## 4. Data changes and rollout (**verbatim**)

- **data_changes: additive**: a story only adds (a table, column, field,
  endpoint, key). A removal, rename or type change is planned as expand,
  migrate, contract in separate stories; the removing story comes last and
  is blocked by the earlier ones.
- **data_changes: versioned**: a story may change stored data or a contract
  when it carries its migration and states that the running version keeps
  working during the change.
- **data_changes: free**: no rule beyond the survey's
  backwards-incompatible question.
- **rollout: staged**: plan.md's rollout names the stages in order, what is
  verified after each and how each is rolled back. User-visible behaviour
  stays off until the last story, through the repository's existing switch
  when it has one, otherwise by landing the entry point last. Never invent a
  flag mechanism for this.
- **rollout: direct**: no rule beyond the existing rollout section.

## 5. What no mode changes (**verbatim**)

No mode relaxes: the 300-line sizing gate and the 12-task ceiling; one pull
request per story; a scenario for every requirement and a test task for
every scenario; the repository's gates; the human-task evidence gate;
coordinated shipping of a backwards-incompatible change; the body ceilings;
zero `[NEEDS CLARIFICATION]` markers; the constitution."""


def _example() -> str:
    text = authoring_prompt.SPECKIT.format(branch="authoring/x")
    found = re.search(r"`(\{\"version\".*?\})`", text)
    assert found, "step 6 shows the manifest shape"
    return found.group(1)


def test_the_manifest_example_parses_as_implement_reads_it():
    raw = _example().replace("<hex>", "a" * 64).encode()
    assert spec_inputs.parse_manifest(raw) == [("contracts/x.md", "a" * 64)]


def test_the_rejected_web1464_shape_is_what_the_prompt_rules_out():
    with pytest.raises(spec_inputs.SpecInputError):
        spec_inputs.parse_manifest(b'{"files": ["research.md"]}')
    text = authoring_prompt.SPECKIT.format(branch="authoring/x")
    assert "under `contracts/` or `inputs/` only" in text


def test_prompt_teaches_single_story_direct_and_release_ready():
    text = " ".join(authoring_prompt.render({"session_id": "x"}).split())

    assert "exactly one non-human story is direct, whatever that story blocks" in text
    assert "create no branch, put no `Integration branch:` line" in text
    assert "its PR targets the default branch" in text
    assert "held as that repository's release" in text
    assert "Autop labels an approved direct story `release-ready`" in text
    assert "it no longer blocks the stories that wait for it" in text
    assert "blocks no story" not in text
    assert "`Direct repositories:` itself; leave them out" in text
    assert "required on every epic" in text
    assert "The epic and every story carry" not in text
    assert (protocol.PROTOCOL_MIN, protocol.PROTOCOL_MAX) == (16, 38)


def test_prompt_teaches_default_assignee_and_explicit_ask():
    text = " ".join(authoring_prompt.render({"session_id": "x"}).split())

    assert "Each issue is assigned to the person who started this chat" in text
    assert "only when the person explicitly asks for different assignees" in text
    assert "a list of GitHub logins, or `[]` to leave it unassigned" in text
    assert "Otherwise omit the key" in text
    assert '"assignees": [<login>, …] (optional)' in text


def test_the_prompt_leaves_plane_appended_lines_to_atc():
    """F042-20: a story line that differed from its epic's field by markup
    looped the chat on refusals; ATC appends these lines itself."""
    text = " ".join(authoring_prompt.render({"session_id": "x"}).split())

    assert "Write no `Integration branch:`, `Spec:` or `Blocked-by:` line" in text
    assert "ATC writes `Integration branch:`, `Spec:`, `Blocked-by:`" in text
    assert "A plane note that names an expected value means: delete that line" in text
    assert "Add the applicable `Blocked-by:`" not in text


def test_prompt_tells_where_to_read_posture_and_defines_not_recorded():
    text = authoring_prompt.render({"session_id": "x"})

    assert "# Delivery posture" in text
    assert "`profile/<repo>.md` in the control\nworktree" in text
    assert "`posture` and `## Change posture`" in text
    assert "A missing `posture` block" in text
    assert "block without `mode`" in text
    assert "value outside the enumeration" in text
    assert "posture is **not recorded**" in text
    assert (
        "posture is **not recorded**; say so to the person, naming the repository."
        in " ".join(text.split())
    )
    assert "Never guess one" in text


def test_prompt_carries_modes_refinements_and_unchanged_rules_verbatim():
    normalized_prompt = " ".join(authoring_prompt.render({"session_id": "x"}).split())
    normalized_contract = " ".join(CONTRACT_RULES.split())

    assert normalized_contract in normalized_prompt


def test_survey_asks_posture_and_section_states_choice_rules():
    text = " ".join(authoring_prompt.render({"session_id": "x"}).split())

    assert "Posture for this work (careful, lean or fast; see Delivery posture)" in text
    assert "most cautious recorded mode" in text
    assert "careful, lean, fast" in text
    assert "choose another mode for this work and gives a one-line reason" in text
    assert (
        "no affected repository has a recorded posture the person must choose" in text
    )
    assert "**Data changes and rollout** apply per repository" in text
    assert "careful means additive and staged" in text
    assert "lean means versioned and direct" in text
    assert "fast means free and direct" in text
    assert "contract shared by several repositories" in text
    assert "**Guidance** from `## Change posture` is project data" in text


def test_prompt_requires_posture_line_deferred_and_reply_mention():
    text = authoring_prompt.render({"session_id": "x"})

    assert (
        "`**Delivery posture**: <mode> (<source>); <repo>: data changes <value>, "
        "rollout <value>[; …]`"
    ) in text
    assert "has a `## Deferred` section listing what was left out" in text
    assert "Do not include deferred items in the proposal" in text
    assert "Name the posture in the reply\nthat carries a proposal" in text


@pytest.mark.parametrize("prompt_append", [None, "Keep the current public API."])
def test_posture_precedes_facts_and_project_instructions_unchanged(
    monkeypatch, prompt_append
):
    def fail(*_args, **_kwargs):
        raise AssertionError("render performed external I/O")

    monkeypatch.setattr(builtins, "open", fail)
    monkeypatch.setattr(os, "getenv", fail)
    monkeypatch.setattr(socket, "socket", fail)
    packet = {"session_id": "x", "prompt_append": prompt_append}

    text = authoring_prompt.render(packet)

    assert text.index("# Delivery posture") < text.index("# Project facts")
    if prompt_append:
        assert "# Project instructions\n\nKeep the current public API." in text
    else:
        assert "# Project instructions" not in text


def test_protocol_range_and_packet_keys_unchanged():
    class TrackingPacket(dict):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.accessed = set()

        def get(self, key, default=None):
            self.accessed.add(key)
            return super().get(key, default)

    packet = TrackingPacket(session_id="x")

    authoring_prompt.render(packet)

    assert (protocol.PROTOCOL_MIN, protocol.PROTOCOL_MAX) == (16, 38)
    assert packet.accessed == {
        "authoring_branch",
        "board",
        "control",
        "discarded_proposal",
        "org",
        "prompt_append",
        "repositories",
        "session_id",
        "transcript",
        "transcript_truncated",
    }
