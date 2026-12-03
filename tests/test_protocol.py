from autop_runner import protocol


def test_protocol_max_and_flow_kind():
    # Control specs 086 and 087 US5 share 34: guard refusals and mobile
    # runner capability reporting.
    assert protocol.PROTOCOL_MAX == 34
    assert protocol.PROJECT_AUDIT == 24
    assert "project_audit" in protocol.FLOWS


def test_read_repositories_require_protocol_33():
    """Released max-32 runners must not claim read-repository packets."""
    assert protocol.READ_REPOS == 33 < protocol.PROTOCOL_MAX == 34
    assert protocol.AUTOP_BLOCKERS == protocol.PROTOCOL_MAX


def test_protocol_26_names_epic_findings():
    assert protocol.EPIC_FINDINGS == 26 < protocol.PROTOCOL_MAX
