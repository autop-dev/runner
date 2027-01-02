"""Runner acceptance matrix for the unified-comment wire contract (US5)."""

from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from autop_runner import protocol
from autop_runner.executor import comment_contract as contract

FIXTURES = Path(__file__).parent / "fixtures"


def _packet(**request_overrides):
    request = {
        "id": str(uuid.uuid4()),
        "revision": 3,
        "source_digest": "a" * 64,
        "surface": "issue_comment",
        "number": 17,
        "target_kind": "issue",
        "head_sha": None,
    } | request_overrides
    return {
        "request": request,
        "instruction": "@autop please explain the current state",
        "context": (
            "BEGIN UNTRUSTED COMMENT CONTEXT\nprior comment"
            "\nEND UNTRUSTED COMMENT CONTEXT"
        ),
        "facts": [{"id": "state", "text": "o" * 1000, "source": "issue#17"}],
        "route": {
            "flow": "retro",
            "full": {"provider": "claude"},
            "cheap": None,
            "fallbacks": [],
            "open_circuits": [],
            "timeout_seconds": None,
        },
        "min_protocol": protocol.COMMENT_INTERPRET,
    }


def _result(packet, **overrides):
    request = packet["request"]
    return {
        "request_id": request["id"],
        "revision": request["revision"],
        "source_digest": request["source_digest"],
        "kind": "plan",
        "template": "code",
        "question": None,
        "reason_code": None,
        "fact_ids": [],
    } | overrides


def _parse(packet, result):
    return contract.parse_result(json.dumps(result), packet)


def _contract_fixture(repository):
    path = FIXTURES / f"{repository}_comment_contract.json"
    return json.loads(path.read_text())


def _fixture_result(packet, case):
    result = _result(packet, **case["overrides"])
    for field in case.get("remove", ()):
        result.pop(field)
    return result


def test_comment_contract_valid():
    """S5.1/FR-004/FR-013: all bounded shapes retain source identity."""
    issue = _packet()
    pr = _packet(target_kind="pr", head_sha="b" * 40)
    cases = [
        (issue, _result(issue, template=name))
        for name in ("code", "review", "code_review")
    ] + [
        (pr, _result(pr, template="review_fix_review")),
        (issue, _result(issue, template="explain", fact_ids=["state"])),
        (
            issue,
            _result(
                issue,
                kind="clarify",
                template=None,
                question="q" * 400,
            ),
        ),
        *[
            (
                issue,
                _result(
                    issue,
                    kind="refuse",
                    template=None,
                    reason_code=reason,
                ),
            )
            for reason in ("unsupported", "insufficient_context")
        ],
    ]

    assert contract.parse_packet(issue) == issue
    assert [_parse(packet, result) for packet, result in cases] == [
        result for _, result in cases
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        parsed = list(pool.map(lambda pair: _parse(*pair), cases * 4))
    assert parsed == [result for _, result in cases] * 4


def test_comment_contract_invalid():
    """S5.2/FR-004: malformed or foreign data yields no partial plan."""
    packet = _packet()
    valid = _result(packet)
    invalid_results = [
        valid | {"extra": "field"},
        valid | {"template": ["code", "review"]},
        valid | {"target_repo": "foreign/repo"},
        valid | {"request_id": str(uuid.uuid4())},
        valid | {"revision": True},
        valid | {"source_digest": "b" * 64},
        valid | {"fact_ids": ["unknown"]},
        valid | {"kind": "clarify", "template": None, "question": "q" * 401},
        valid | {"kind": "refuse", "template": None, "reason_code": "other"},
        valid | {"template": "review_fix_review"},
        valid | {"kind": "clarify", "template": None, "question": "bad\x00q"},
    ]
    assert all(_parse(packet, result) is None for result in invalid_results)
    assert contract.parse_result(json.dumps(valid) + " " * 8192, packet) is None

    bad_packets = [
        packet | {"repository": "foreign/repo"},
        packet | {"min_protocol": protocol.COMMENT_INTERPRET - 1},
        packet | {"instruction": "x" * contract.MAX_BUNDLE_BYTES},
        packet | {"request": packet["request"] | {"repo": "foreign/repo"}},
        packet | {"request": packet["request"] | {"target_kind": "repo"}},
        packet
        | {
            "request": packet["request"]
            | {"surface": "review_comment", "target_kind": "issue"}
        },
        packet | {"facts": [packet["facts"][0] | {"action": "code"}]},
        packet | {"route": packet["route"] | {"flow": "implement"}},
        packet | {"route": packet["route"] | {"full": {"provider": "gemini"}}},
    ]
    assert all(contract.parse_packet(candidate) is None for candidate in bad_packets)
    assert all(_parse(candidate, valid) is None for candidate in bad_packets)


def test_comment_contract_rejects_duplicate_result_keys():
    """S5.2/FR-004: duplicate raw JSON actions are ambiguous and invalid."""
    packet = _packet()
    raw = json.dumps(_result(packet), separators=(",", ":")).replace(
        '"template":"code"', '"template":"code","template":"review"'
    )

    assert contract.parse_result(raw, packet) is None


def test_comment_contract_compatibility():
    """S5.3/FR-013: ATC and runner fixtures agree across rollout."""
    atc = _contract_fixture("atc")
    runner = _contract_fixture("runner")
    assert {key: value for key, value in atc.items() if key != "source"} == {
        key: value for key, value in runner.items() if key != "source"
    }

    fixture_protocol = runner["protocol"]
    assert fixture_protocol["minimum"] == protocol.PROTOCOL_MIN
    # The pinned peers keep their original range across newer runner versions.
    current_negotiated = min(fixture_protocol["maximum"], protocol.PROTOCOL_MAX)
    assert current_negotiated == fixture_protocol["maximum"]
    assert fixture_protocol["feature"] == protocol.COMMENT_INTERPRET
    assert "comment_interpret" in protocol.FLOWS
    assert protocol.EPIC_FINDINGS == 26 < protocol.COMMENT_INTERPRET
    assert sorted(contract.RESULT_FIELDS) == runner["result_fields"]
    assert sorted(contract.TEMPLATES) == runner["templates"]
    assert sorted(contract.REASONS) == runner["reasons"]

    for fixture in (atc, runner):
        for case in fixture["accepted"]:
            packet = _packet(target_kind=case["target_kind"])
            if case["target_kind"] == "pr":
                packet["request"]["head_sha"] = "b" * 40
            assert _parse(packet, _fixture_result(packet, case)) is not None, case[
                "name"
            ]
        for case in fixture["rejected"]:
            packet = _packet(target_kind=case["target_kind"])
            assert _parse(packet, _fixture_result(packet, case)) is None, case["name"]

    negotiated = min(
        fixture_protocol["maximum"], fixture_protocol["older_runner_maximum"]
    )
    assert negotiated == fixture_protocol["older_job_negotiated"]
    assert (fixture_protocol["older_job_minimum"] <= negotiated) is fixture_protocol[
        "older_job_claimable"
    ]
    assert (fixture_protocol["feature"] <= negotiated) is fixture_protocol[
        "feature_claimable_by_older_runner"
    ]
    assert (fixture_protocol["feature"] <= current_negotiated) is fixture_protocol[
        "feature_claimable_by_current_runner"
    ]
