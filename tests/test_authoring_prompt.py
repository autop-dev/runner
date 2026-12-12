"""The authoring prompt's `inputs.json` example is a manifest implement
accepts (web#1464: an authored manifest of bare names stopped every story)."""

from __future__ import annotations

import re

import pytest

from autop_runner import protocol
from autop_runner.executor import authoring_prompt, spec_inputs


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
