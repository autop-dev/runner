from autop_runner.client import PlaneClient
from tests.fakeplane import CREDENTIAL, FakePlane


def test_publishing_token_sends_read_repo_only_when_given():
    plane = FakePlane()
    plane.add_job(duration_seconds=0)
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    job = client.claim(wait_seconds=0, request_id="req-12345678")["job"]

    client.publishing_token(job)
    client.publishing_token(job, read_repo="org/api")

    bodies = [body for path, body in plane.requests if path.endswith("/token")]
    assert "read_repo" not in bodies[0]
    assert bodies[1]["read_repo"] == "org/api"
