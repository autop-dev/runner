"""An in-process fake of `/api/runner/v1` (httpx transport) with the plane's
contract: one-time enrollment, bearer credential, 426 on disjoint ranges,
claim replay by request id, epoch-fenced lease calls, sequenced idempotent
events with gap reporting, and one terminal transition per attempt.

Knobs let tests inject what the real plane does under stress: outages
(`down_for`), stale leases, a cancel or drain request, and a sequence gap.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from typing import Any

import httpx

ENROLL = "autop_enroll_" + "e" * 40
CREDENTIAL = "autop_runner_" + "c" * 40
# The Autop Coder bot identity the plane sends when a project names none
# (spec 027 FR-003).
BOT_IDENTITY = {
    "name": "autop-coder[bot]",
    "email": "334160847+autop-coder[bot]@users.noreply.github.com",
}


class FakePlane:
    def __init__(
        self, plane_range: tuple[int, int] = (16, 16), *, profile: str | None = None
    ):
        self.plane_range = plane_range
        self.profile = profile
        # The claim reply's `git_identity` (spec 027); None omits the key, as a
        # plane older than protocol 16 would.
        self.git_identity: dict[str, Any] | None = dict(BOT_IDENTITY)
        self.enrollment_used = False
        self.offer: dict[str, Any] | None = {
            "name": "macmini-1",
            "max_concurrent_jobs": 2,
            "policy": {"repos": ["autop-dev/example"], "runtimes": ["claude"]},
            "protocol_min": 16,
            "protocol_max": 16,
        }
        self.queue: list[dict[str, Any]] = []
        self.claims: dict[str, dict[str, Any]] = {}  # request_id → packet
        self.events: dict[str, list[dict[str, Any]]] = {}  # attempt → events
        self.terminal: dict[str, dict[str, Any]] = {}  # attempt → report
        self.heartbeats = 0
        self.cancel = False
        self.drain = False
        self.stale: set[str] = set()  # attempts that lost their lease
        self.gap_once: str | None = None  # attempt: first events call reports gap 1
        self.down_for = 0  # next N requests answer 503
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.auth_headers: list[str] = []
        self.tokens: list[str] = []
        # The plane's 422 for a publishing token (a `Rejected` tenancy rule).
        self.refuse_tokens: str | None = None
        # The plane's claim gate (`LeaseStore.claim_next`): when on, a job is
        # offered only to a claim negotiated at its `packet.min_protocol`.
        self.claim_gate = False
        self.claim_protocols: list[int] = []  # negotiated version per claim
        self.slots = 1  # the registration's effective max_concurrent_jobs
        # Control spec 028: a pending request answered instead of a job, the
        # record `POST /control` answers (queued replies first), the bodies
        # it received, and a hook run after each report.
        self.control_requested: dict[str, Any] | None = None
        self.control_replies: list[dict[str, Any]] = []
        self.control_state: dict[str, Any] = {"state": None}
        self.control_reports: list[dict[str, Any]] = []
        self.on_control: Callable[[], None] | None = None
        # Control spec 028 US8: the bodies `POST /load` received.
        self.loads: list[dict[str, Any]] = []
        self._ids = itertools.count(1)

    def add_job(
        self, kind: str = "noop", repo: dict | None = None, **packet: Any
    ) -> str:
        job_id = f"job-{next(self._ids)}"
        self.queue.append(
            {"job_id": job_id, "kind": kind, "packet": packet, "repo": repo}
        )
        return job_id

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/runner/v1")
        body = json.loads(request.content or b"{}")
        self.requests.append((path, body))
        self.auth_headers.append(request.headers.get("authorization", ""))
        if self.down_for > 0:
            self.down_for -= 1
            return httpx.Response(503)
        token = request.headers.get("authorization", "")[7:]
        if request.method == "GET":
            if path == "/control":
                if token != CREDENTIAL:
                    return httpx.Response(
                        401, json={"detail": "invalid runner credential"}
                    )
                return httpx.Response(200, json=self.control_state)
            if path != "/enrollment":
                return httpx.Response(404, json={"detail": "not found"})
            if self.offer is None:  # a plane older than protocol 2
                return httpx.Response(404, json={"detail": "not found"})
            if token != ENROLL or self.enrollment_used:
                return httpx.Response(401, json={"detail": "invalid runner credential"})
            return httpx.Response(200, json=self.offer)
        if path == "/register":
            return self._register(token, body)
        if token != CREDENTIAL:
            return httpx.Response(401, json={"detail": "invalid runner credential"})
        if path == "/claim":
            return self._claim(body)
        if path == "/control":
            return self._control(body)
        if path == "/load":
            self.loads.append(body)
            return httpx.Response(204)
        action = path.split("/")[-1]
        attempt = body["attempt_id"]
        if attempt in self.terminal:
            report = self.terminal[attempt]
            if action in {"complete", "fail", "abandon"} and report["action"] == action:
                return httpx.Response(200, json={"job_state": report["state"]})
            return httpx.Response(
                409, json={"detail": "stale_lease", "reason": "terminal"}
            )
        if attempt in self.stale:
            return httpx.Response(
                409, json={"detail": "stale_lease", "reason": "superseded"}
            )
        return getattr(self, f"_{action}")(attempt, body)

    def _token(self, attempt: str, body: dict[str, Any]) -> httpx.Response:
        if self.refuse_tokens is not None:
            return httpx.Response(422, json={"detail": self.refuse_tokens})
        token = f"ghs_jobtoken{next(self._ids):04d}" + "t" * 24
        self.tokens.append(token)
        return httpx.Response(
            200,
            json={
                "token": token,
                "expires_at": "2099-01-01T00:00:00Z",
                "repo": "acme/api",
                "permissions": {},
            },
        )

    def _register(self, token: str, body: dict[str, Any]) -> httpx.Response:
        low = max(self.plane_range[0], body["protocol_min"])
        high = min(self.plane_range[1], body["protocol_max"])
        if low > high:
            return httpx.Response(
                426,
                json={
                    "detail": "incompatible protocol",
                    "plane_min": self.plane_range[0],
                    "plane_max": self.plane_range[1],
                },
            )
        reply: dict[str, Any] = {
            "runner_id": "runner-1",
            "protocol": high,
            "claim_wait_seconds": 0,
            "lease_seconds": 60,
            "heartbeat_seconds": 1,
            "capabilities": {
                "repos": body.get("repos_ready", []),
                "runtimes": body.get("runtimes_ready", []),
                "max_concurrent_jobs": self.slots,
            },
            "ignored": {"repos": [], "runtimes": []},
            "drain_requested": False,
        }
        if self.profile is not None:
            reply["profile"] = self.profile
        if token == ENROLL and not self.enrollment_used:
            self.enrollment_used = True
            return httpx.Response(200, json={**reply, "credential": CREDENTIAL})
        if token == CREDENTIAL:
            return httpx.Response(200, json=reply)
        return httpx.Response(401, json={"detail": "invalid runner credential"})

    def _control(self, body: dict[str, Any]) -> httpx.Response:
        self.control_reports.append(body)
        reply = self.control_replies.pop(0) if self.control_replies else None
        if self.on_control is not None:
            self.on_control()
        return httpx.Response(200, json=reply or self.control_state)

    def _claim(self, body: dict[str, Any]) -> httpx.Response:
        if self.drain:
            return httpx.Response(200, json={"job": None, "drain_requested": True})
        if self.control_requested is not None:
            return httpx.Response(
                200,
                json={
                    "job": None,
                    "drain_requested": False,
                    "control_requested": self.control_requested,
                },
            )
        rid = body.get("request_id")
        if rid in self.claims:
            return httpx.Response(
                200, json={"job": self.claims[rid], "drain_requested": False}
            )
        protocol = min(self.plane_range[1], body["protocol_max"])
        if max(self.plane_range[0], body["protocol_min"]) > protocol:
            return httpx.Response(426, json={"detail": "incompatible protocol"})
        self.claim_protocols.append(protocol)

        def offerable(job: dict[str, Any]) -> bool:
            # Like the plane's COALESCE: a malformed minimum is never offered.
            need = job["packet"].get("min_protocol", 1)
            return type(need) is int and need <= protocol

        offered = [
            job
            for job in self.queue
            if (not body.get("kinds") or job["kind"] in body["kinds"])
            and (not self.claim_gate or offerable(job))
        ]
        if not offered:
            return httpx.Response(200, json={"job": None, "drain_requested": False})
        job = offered[0]
        self.queue.remove(job)
        packet = {
            **job,
            "attempt_id": f"att-{job['job_id']}",
            "epoch": 1,
            "protocol": protocol,  # the attempt's negotiated version
            "heartbeat_seconds": 1,
            "lease_seconds": 60,
        }
        if self.git_identity is not None:
            packet["git_identity"] = self.git_identity
        self.claims[rid] = packet
        return httpx.Response(200, json={"job": packet, "drain_requested": False})

    def _heartbeat(self, attempt: str, body: dict[str, Any]) -> httpx.Response:
        self.heartbeats += 1
        return httpx.Response(
            200,
            json={
                "cancel_requested": self.cancel,
                "drain_requested": self.drain,
                "lease_expires_at": "x",
                "server_time": "y",
            },
        )

    def _events(self, attempt: str, body: dict[str, Any]) -> httpx.Response:
        stored = self.events.setdefault(attempt, [])
        if self.gap_once == attempt:
            self.gap_once = None
            del stored[:]  # the plane "lost" them: expect 1 again
            return httpx.Response(
                409, json={"detail": "sequence_gap", "expected_sequence": 1}
            )
        expected = len(stored) + 1
        for event in sorted(body["events"], key=lambda e: e["sequence"]):
            if event["sequence"] < expected:
                continue
            if event["sequence"] > expected:
                return httpx.Response(
                    409, json={"detail": "sequence_gap", "expected_sequence": expected}
                )
            stored.append(event)
            expected += 1
        return httpx.Response(200, json={"next_sequence": expected})

    def _finish(self, attempt: str, action: str, body: dict[str, Any], state: str):
        self.terminal[attempt] = {"action": action, "state": state, **body}
        return httpx.Response(200, json={"job_state": state})

    def _complete(self, attempt, body):
        return self._finish(attempt, "complete", body, "succeeded")

    def _fail(self, attempt, body):
        return self._finish(attempt, "fail", body, "failed")

    def _abandon(self, attempt, body):
        state = "cancelled" if self.cancel else "queued"
        return self._finish(attempt, "abandon", body, state)
