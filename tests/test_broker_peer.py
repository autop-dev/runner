"""A job's token broker admits only its agent and runner sessions."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys

import pytest

from autop_runner.client import PlaneClient
from autop_runner.credentials import broker as brokers
from autop_runner.credentials.broker import TokenBroker, request_token
from autop_runner.credentials.peer import parent_pid, peer_pid
from autop_runner.executor.runtime_prep import popen_registered_session
from autop_runner.protocol import PROTOCOL_MAX, PROTOCOL_MIN
from tests.fakeplane import CREDENTIAL, FakePlane


def _request_or_closed(socket_path: str) -> dict:
    try:
        return request_token(socket_path, timeout=5)
    except OSError:
        return {"error": "connection closed"}


@pytest.fixture
def leased():
    plane = FakePlane()
    plane.add_job(duration_seconds=0)
    client = PlaneClient(
        "https://api.autop.test", CREDENTIAL, transport=plane.transport()
    )
    job = client.claim(wait_seconds=0, request_id="req-broker-peer")["job"]
    with TokenBroker(client, job) as broker:
        yield plane, job, broker


def _child_requests(
    socket_paths: list[str],
    *,
    allowed_by: tuple[TokenBroker, ...] = (),
    new_session: bool = True,
    nested_session: bool = False,
) -> tuple[list[dict], int]:
    request_code = """
import json
import sys
from autop_runner.credentials.broker import request_token

def request_or_closed(path):
    try:
        return request_token(path, timeout=5)
    except OSError:
        return {"error": "connection closed"}

print(json.dumps([request_or_closed(path) for path in sys.argv[1:]]))
"""
    code = request_code
    if nested_session:
        code = """
import subprocess
import sys

result = subprocess.run(
    [sys.executable, "-c", sys.argv[1], *sys.argv[2:]],
    check=False,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    start_new_session=True,
)
sys.stdout.write(result.stdout)
sys.stderr.write(result.stderr)
raise SystemExit(result.returncode)
"""
    assert len(allowed_by) <= 1
    proc = popen_registered_session(
        [
            sys.executable,
            "-c",
            code,
            *([request_code] if nested_session else []),
            *socket_paths,
        ],
        token_broker=allowed_by[0] if allowed_by else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=new_session,
    )
    try:
        stdout, stderr = proc.communicate(timeout=10)
    finally:
        for broker in allowed_by:
            broker.forget_session(proc.pid)
    assert proc.returncode == 0, stderr
    return json.loads(stdout), proc.pid


def test_a_process_in_the_jobs_session_gets_a_token(leased):
    plane, _, broker = leased

    answers, _ = _child_requests([str(broker.socket_path)], allowed_by=(broker,))

    assert answers[0]["token"] == plane.tokens[-1]


def test_a_registered_agents_new_session_descendant_gets_a_token(leased):
    plane, _, broker = leased

    answers, _ = _child_requests(
        [str(broker.socket_path)], allowed_by=(broker,), nested_session=True
    )

    assert answers[0]["token"] == plane.tokens[-1]


def test_another_jobs_session_is_refused_and_logged_without_a_token(leased, caplog):
    plane, _, broker_a = leased
    plane.add_job(duration_seconds=0)
    job_b = broker_a.client.claim(wait_seconds=0, request_id="req-other-job")["job"]
    with TokenBroker(broker_a.client, job_b) as broker_b:
        mark = broker_b.mark()
        with caplog.at_level(logging.WARNING, logger="autop.runner.broker"):
            answers, pid = _child_requests(
                [str(broker_a.socket_path), str(broker_b.socket_path)],
                allowed_by=(broker_a,),
            )

    assert "token" in answers[0]
    assert "token" not in answers[1]
    assert broker_b.refusal_since(mark) == brokers.Refusal(
        "unavailable", "peer session refused"
    )
    refusal_lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("token request refused:")
    ]
    assert refusal_lines == [
        f"token request refused: job {job_b['job_id']} peer pid {pid}"
    ]
    assert all(token not in refusal_lines[0] for token in plane.tokens)
    assert CREDENTIAL not in refusal_lines[0]


def test_a_runner_owned_subprocess_is_served(leased):
    plane, _, broker = leased

    answers, _ = _child_requests([str(broker.socket_path)], new_session=False)

    assert answers[0]["token"] == plane.tokens[-1]


def test_an_unidentifiable_peer_is_refused(leased, monkeypatch, caplog):
    _, job, broker = leased
    monkeypatch.setattr(brokers, "peer_pid", lambda _conn: None)
    mark = broker.mark()

    with caplog.at_level(logging.WARNING, logger="autop.runner.broker"):
        answer = _request_or_closed(str(broker.socket_path))

    assert "token" not in answer
    assert broker.refusal_since(mark) == brokers.Refusal(
        "unavailable", "peer session refused"
    )
    assert [record.getMessage() for record in caplog.records] == [
        f"token request refused: job {job['job_id']} peer pid None"
    ]


def test_an_unreadable_parent_chain_is_refused(leased, monkeypatch, caplog):
    _, job, broker = leased
    monkeypatch.setattr(brokers.os, "getsid", lambda _pid: -1)
    monkeypatch.setattr(brokers, "registered_ancestor", lambda _pid, _roots: None)
    mark = broker.mark()

    with caplog.at_level(logging.WARNING, logger="autop.runner.broker"):
        answer = _request_or_closed(str(broker.socket_path))

    assert "token" not in answer
    assert broker.refusal_since(mark) == brokers.Refusal(
        "unavailable", "peer session refused"
    )
    assert [record.getMessage() for record in caplog.records] == [
        f"token request refused: job {job['job_id']} peer pid {os.getpid()}"
    ]


def test_parent_pid_accepts_a_non_utf8_linux_process_name(monkeypatch):
    stat = b"123 (agent-\xff) S 456 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0"
    monkeypatch.setattr("pathlib.Path.read_bytes", lambda _path: stat)

    assert parent_pid(123) == 456


def test_forgetting_a_session_removes_its_descendant_root(leased, monkeypatch):
    plane, _, broker = leased
    root = 999_999
    monkeypatch.setattr(brokers.os, "getsid", lambda _pid: -1)
    monkeypatch.setattr(
        brokers,
        "registered_ancestor",
        lambda _pid, roots: root if root in roots else None,
    )
    broker.register_session(root)

    answer = _request_or_closed(str(broker.socket_path))

    assert answer["token"] == plane.tokens[-1]
    broker.forget_session(root)
    mark = broker.mark()

    answer = _request_or_closed(str(broker.socket_path))

    assert "token" not in answer
    assert broker.refusal_since(mark) == brokers.Refusal(
        "unavailable", "peer session refused"
    )


def test_the_socket_is_gone_after_the_job(leased):
    _, _, broker = leased

    broker.stop()

    assert not broker.socket_path.exists()
    with pytest.raises(OSError):
        request_token(str(broker.socket_path))


@pytest.mark.skipif(
    not (sys.platform.startswith("linux") or sys.platform == "darwin"),
    reason="peer process ids are supported only on Linux and macOS",
)
def test_peer_pid_reads_the_connecting_process_on_this_platform():
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with left, right:
        assert peer_pid(left) == os.getpid()


def test_protocol_constants_match_current_range():
    assert (PROTOCOL_MIN, PROTOCOL_MAX) == (16, 35)
