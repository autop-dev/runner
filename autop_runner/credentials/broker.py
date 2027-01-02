"""The runner-process side: a per-job Unix-socket token server.

Wire format (local only): the client sends one line `token\n` or
`token <owner>/<repo>\n`; the broker answers one JSON line,
`{"token": ..., "expires_at": ...}` or `{"error": "..."}`.
A recorded Solo GitHub repository answers with a repo and `gh_mode`, without
a token. The runner's in-process publishing preflight still checks the plane.
`push\n` is answered with the refs and repository the job's `git push` may
write plus its runner-owned scratch root, without asking the plane.
`push <capability>\n` serves a short-lived runner-owned preservation scope.
`forge <JSON>\n` carries `{"op": ..., "args": {...}}` from the runner PID only.
Anything else is closed without an answer.

Refusals are remembered in-process (`Refusal`, core 0471f06/f597b8d adapted):
the git credential helper prints nothing when refused, so git only says
"could not read Username" — the *why* lives here. An executor classifies a
failed git/gh call by asking the live broker behind its job environment
(`for_env`) whether it refused since a `mark()`; the answer is never a token
and never reaches the agent, which cannot write it either (no file).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import pathlib
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from autop_runner import gitenv
from autop_runner.client import (
    PlaneClient,
    PlaneError,
    PlaneUnavailable,
    Refused,
    StaleLease,
)
from autop_runner.credentials.peer import peer_pid, registered_ancestor
from autop_runner.isolation import Isolation, current

log = logging.getLogger("autop.runner.broker")

# How long a token request waits out an unavailable plane (a deploy's restart),
# and the client side's matching wait for the answer.
UNAVAILABLE_BUDGET = 180.0
CLIENT_TIMEOUT = UNAVAILABLE_BUDGET + 30.0

# Live brokers by socket path: how a git/gh failure under a job environment
# finds the broker that served (or refused) it. In-process only.
_LIVE: dict[str, TokenBroker] = {}
_LIVE_LOCK = threading.Lock()


@dataclasses.dataclass(frozen=True)
class Refusal:
    """Why the broker had no token for one request.

    * `credential` — the plane refused under a tenancy rule (paused project,
      unverified org, repo outside the project, Coder App not covering the
      repo): the job's credential is invalid until an operator fixes it.
    * `fenced` — the lease is stale: this attempt no longer owns the job. Never
      a credential incident; the job ends as a lost lease does.
    * `unavailable` — the plane (or GitHub behind it) could not answer, or
      any other refusal: transient as far as this job can tell.
    """

    kind: str
    reason: str


class TokenBroker:
    def __init__(
        self,
        client: PlaneClient,
        job: dict[str, Any],
        *,
        on_stale: Callable[[], None] | None = None,
        audit_repo: str | None = None,
        gh_mode: str = "",
        push_refs: str = "",
        push_repo: str = "",
        read_repos: frozenset[str] = frozenset(),
        push_scratch: bool = False,
        isolation: Isolation | None = None,
        lease_lost: threading.Event | None = None,
    ):
        self.isolation = isolation or current()
        self.audit_repo = audit_repo
        self.client = client
        self.job = job
        # The `gh` shim's mode, sent with every token (spec 042 S6.2): the
        # runner's word, so an agent that unsets `AUTOP_GH_MODE` keeps it.
        self.gh_mode = gh_mode
        self.solo_gh_repo = ""
        if gitenv.RUNNER_PROFILE == "solo":
            repo = (job.get("repo") or {}).get("github_repo")
            if (
                isinstance(repo, str)
                and re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
                and repo.split("/")[1] not in {".", ".."}
            ):
                self.solo_gh_repo = repo
        # Runner-owned command-guard input; an agent cannot unset it.
        self.job_kind = str(job.get("kind") or "")
        # The refs the `git` shim lets a push write, asked of this process so
        # no environment the agent sets can widen them (spec 042 S6.2, #203).
        self.push_refs = push_refs
        # The one repository such a push may reach (spec 042 FR-038).
        self.push_repo = push_repo
        self._lease_lost = lease_lost
        self._solo_push = gitenv.RUNNER_PROFILE == "solo" and self.job_kind in {
            "implement",
            "pre_review",
            "pr_review",
            "address_review",
        }
        if self._solo_push:
            directory = gitenv.local_git_directory(
                (job.get("repo") or {}).get("git_dir")
            )
            self.push_repo = str(directory) if directory is not None else ""
        self.read_repos = frozenset(read_repos)
        self._read_repos = {repo.casefold(): repo for repo in self.read_repos}
        # A stale-lease refusal ends the job the way a lost heartbeat does
        # (`LeaseSession.lose`): at once, not at the next heartbeat tick.
        self.on_stale = on_stale
        self._refusals = 0
        self._last_refusal: Refusal | None = None
        self._read_token_requests: set[str] = set()
        self._read_token_issues: set[str] = set()
        self._state_lock = threading.Lock()
        self._runner_session = os.getsid(0)
        self._allowed_sessions = {self._runner_session}
        self._agent_roots: set[int] = set()
        self._push_scopes: dict[str, str] = {}
        self._push_scope_lock = threading.Lock()
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="autop-job-"))
        if len(str(self.dir / "token.sock")) > 100:
            # AF_UNIX paths are capped (~104 bytes on macOS, whose $TMPDIR is
            # long); fall back to a short private directory.
            shutil.rmtree(self.dir, ignore_errors=True)
            self.dir = pathlib.Path(tempfile.mkdtemp(prefix="autop-", dir="/tmp"))
        # Group write here would let agents replace runner-owned shim directories.
        # Only the scratch child may be group-writable.
        os.chmod(self.dir, 0o2750 if self.isolation.separate else 0o700)
        self.scratch = ""
        if push_scratch and not self._solo_push:
            scratch = self.dir / "tmp"
            scratch.mkdir(mode=0o2770 if self.isolation.separate else 0o700)
            os.chmod(scratch, 0o2770 if self.isolation.separate else 0o700)
            self.scratch = os.path.realpath(scratch)
        self.socket_path = self.dir / "token.sock"
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o660 if self.isolation.separate else 0o600)
        # Every git and gh call of the job asks once; parallel agent tool
        # calls and the git helper's retries can stack up while one mint
        # waits on the plane, so the backlog is not the bound that matters.
        self._sock.listen(64)
        self._sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.issued = 0

    def __enter__(self) -> TokenBroker:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def start(self) -> None:
        with _LIVE_LOCK:
            _LIVE[str(self.socket_path)] = self
        self._thread.start()

    def stop(self) -> None:
        with _LIVE_LOCK:
            if _LIVE.get(str(self.socket_path)) is self:
                del _LIVE[str(self.socket_path)]
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _serve(self) -> None:
        # One thread per request: a mint waits on the plane (and GitHub
        # behind it), and served serially one slow answer queued every other
        # git/gh call until the backlog filled and clients saw EAGAIN
        # (`BlockingIOError`). Tokens are never cached: each mint is the
        # plane's current-epoch check (skills#2, landing#43, 2026-10-10).
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except (TimeoutError, OSError):
                continue
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        """Never raises: a client that gave up before its answer (a broken
        pipe on `sendall`) used to end the serving thread, leaving the job
        without credentials until it finished."""
        with conn:
            pid = peer_pid(conn)
            try:
                sid = os.getsid(pid) if pid is not None else None
            except OSError:
                sid = None
            with self._state_lock:
                allowed = sid in self._allowed_sessions
                roots = frozenset(self._agent_roots)
            root = None if allowed else registered_ancestor(pid, roots)
            if root is not None:
                # Registration can end while ancestry is inspected. Confirm
                # the root is still current before serving the request.
                with self._state_lock:
                    allowed = root in self._agent_roots
            if not allowed:
                log.warning(
                    "token request refused: job %s peer pid %s",
                    self.job.get("job_id"),
                    pid,
                )
                self._refused(Refusal("unavailable", "peer session refused"))
                return
            try:
                conn.settimeout(5)
                runner_forge = pid == os.getpid() and gitenv.RUNNER_PROFILE == "solo"
                request = bytearray()
                while len(request) < 256 or (
                    runner_forge and request.startswith(b"forge ")
                ):
                    chunk = conn.recv(
                        256 - len(request) if len(request) < 256 else 65536
                    )
                    if not chunk:
                        return
                    line, newline, _ = chunk.partition(b"\n")
                    request.extend(line)
                    if newline:
                        break
                else:
                    return
                request = bytes(request).strip()
                if request == b"push" or request.startswith(b"push "):
                    scope = request.removeprefix(b"push ").decode(errors="ignore")
                    with self._push_scope_lock:
                        scoped_refs = self._push_scopes.get(scope, "") if scope else ""
                    answer = {
                        "push_refs": scoped_refs or self.push_refs,
                        "push_repo": self.push_repo,
                        "push_scratch": self.scratch,
                        "push_shorthand": bool(
                            self.push_refs and self.gh_mode != "authoring"
                        ),
                    }
                    if self._solo_push and (
                        not (self.push_repo and answer["push_refs"])
                        or (self._lease_lost is not None and self._lease_lost.is_set())
                    ):
                        answer = {"error": "no current Solo push allowance"}
                elif self.solo_gh_repo and (
                    request == b"token" or request.startswith(b"token ")
                ):
                    answer = {"gh_mode": "solo-read", "repo": self.solo_gh_repo}
                    if self._lease_lost is not None and self._lease_lost.is_set():
                        answer = {"error": "no current Solo gh allowance"}
                elif request == b"token":
                    answer = self._answer()
                elif request.startswith(b"token "):
                    name = request[6:].decode(errors="replace").casefold()
                    repo = self._read_repos.get(name)
                    answer = (
                        self._answer(read_repo=repo)
                        if repo
                        else {"error": "not a read repository"}
                    )
                elif request.startswith(b"forge "):
                    answer = (
                        self._forge_answer(request[6:])
                        if runner_forge
                        else {"error": "HTTP 403: forge request refused"}
                    )
                else:
                    return
                conn.settimeout(5)
                conn.sendall(json.dumps(answer).encode() + b"\n")
            except OSError as exc:
                log.warning("token request not answered: %s", type(exc).__name__)
            except Exception:  # the server must outlive any one request
                log.exception("token request failed")

    def _forge_answer(self, payload: bytes) -> dict[str, Any]:
        try:
            request = json.loads(payload)
            op, args = request["op"], request["args"]
            if not isinstance(op, str) or not isinstance(args, dict):
                raise ValueError("invalid forge request")
        except (KeyError, TypeError, ValueError):
            return {"error": "HTTP 422: invalid forge request"}
        try:
            return self.client.forge(self.job, op, args)
        except StaleLease as exc:
            self._refused(_classify(exc))
            return {"error": "HTTP 409: stale lease"}
        except (PlaneUnavailable, ValueError):
            return {"error": "HTTP 503: Solo forge unavailable"}
        except PlaneError as exc:
            status = f"HTTP {exc.status}: " if exc.status else ""
            return {"error": f"{status}forge request failed"}

    def register_session(self, sid: int) -> None:
        """Allow requests from one agent process tree while its root runs."""
        with self._state_lock:
            self._allowed_sessions.add(sid)
            self._agent_roots.add(sid)

    def forget_session(self, sid: int) -> None:
        """Stop allowing an agent process tree after its root ends."""
        with self._state_lock:
            self._agent_roots.discard(sid)
            if sid != self._runner_session:
                self._allowed_sessions.discard(sid)

    def grant_push_scope(self, refs: str) -> str:
        """Grant one runner-owned subprocess a temporary push allowance."""
        token = secrets.token_urlsafe(32)
        with self._push_scope_lock:
            self._push_scopes[token] = refs
        return token

    def revoke_push_scope(self, token: str) -> None:
        with self._push_scope_lock:
            self._push_scopes.pop(token, None)

    def _answer(self, *, read_repo: str | None = None) -> dict[str, Any]:
        if read_repo:
            with self._state_lock:
                self._read_token_requests.add(read_repo.casefold())
        try:
            data = self._mint(read_repo=read_repo)
        except PlaneError as exc:
            # Stale lease, paused project, uninstalled App: fail closed. The
            # message is non-secret by construction (see client.py).
            log.warning("publishing token refused: %s", exc)
            self._refused(_classify(exc))
            return {"error": str(exc)}
        self.issued += 1
        answer = {"token": data["token"], "expires_at": data.get("expires_at")}
        if read_repo:
            with self._state_lock:
                self._read_token_issues.add(read_repo.casefold())
        if self.gh_mode:
            answer["gh_mode"] = self.gh_mode
        if self.job_kind:
            answer["job_kind"] = self.job_kind
        if self.push_refs:
            # The gh shim uses the same runner-held allowance as the git shim
            # to fence `pr create`; an agent cannot widen it through env vars.
            answer["push_refs"] = self.push_refs
        return answer

    def _mint(self, *, read_repo: str | None = None) -> dict[str, Any]:
        """A plane deploy answers 503 for a few minutes (2m40s on 2026-10-11):
        every git/gh call of a running job then failed and in-flight work
        ended `could not verify implementation holds` (atc#188). Ride out an
        unavailable plane up to `UNAVAILABLE_BUDGET`; a refusal (stale lease,
        credential) still answers at once, and every mint stays the plane's
        current-epoch check."""
        deadline = time.monotonic() + UNAVAILABLE_BUDGET
        delay = 2.0
        while True:
            try:
                return self.client.publishing_token(
                    self.job,
                    **(
                        {"read_repo": read_repo}
                        if read_repo
                        else {"audit_repo": self.audit_repo}
                        if self.audit_repo
                        else {}
                    ),
                )
            except PlaneUnavailable:
                if self._stop.is_set() or time.monotonic() + delay > deadline:
                    raise
                log.warning("plane unavailable for a token; retrying in %.0fs", delay)
                self._stop.wait(delay)
                delay = min(delay * 2, 15.0)

    def _refused(self, refusal: Refusal) -> None:
        with self._state_lock:
            self._refusals += 1
            self._last_refusal = refusal
        if refusal.kind == "fenced" and self.on_stale is not None:
            self.on_stale()

    # ── refusal evidence for executors ───────────────────────────────────────

    def mark(self) -> int:
        """A point to ask `refusal_since` about (taken before a git/gh call)."""
        with self._state_lock:
            return self._refusals

    def refusal_since(self, mark: int) -> Refusal | None:
        """The latest refusal after `mark`, or None when every request since
        was served (or none was made)."""
        with self._state_lock:
            return self._last_refusal if self._refusals > mark else None

    def read_token_status(self, repo: str) -> tuple[bool, bool]:
        """Whether this job requested and received a read token for ``repo``."""
        with self._state_lock:
            name = repo.casefold()
            return name in self._read_token_requests, name in self._read_token_issues

    def probe(self) -> Refusal | None:
        """Ask the plane for a token in-process and drop it: None when one was
        issued. The credential preflight's first read — a public repository's
        `ls-remote` never asks the helper, so git alone cannot prove the job
        would be allowed to push."""
        mark = self.mark()
        answer = self._answer()
        return None if "token" in answer else self.refusal_since(mark)


def _classify(exc: PlaneError) -> Refusal:
    if isinstance(exc, StaleLease):
        return Refusal("fenced", str(exc))
    if isinstance(exc, Refused):
        return Refusal("credential", exc.reason)
    if isinstance(exc, PlaneUnavailable):
        return Refusal("unavailable", str(exc))
    # A revoked runner credential or an unexpected answer: not this job's
    # Coder credential, so never a credential incident (the worker's own
    # calls surface a revoked runner).
    return Refusal("unavailable", str(exc))


def for_env(env: Mapping[str, str] | None) -> TokenBroker | None:
    """The live broker serving a job environment (`AUTOP_TOKEN_SOCKET`)."""
    socket_path = (env or {}).get("AUTOP_TOKEN_SOCKET")
    if not socket_path:
        return None
    with _LIVE_LOCK:
        return _LIVE.get(str(socket_path))


def request_token(
    socket_path: str, timeout: float = CLIENT_TIMEOUT, *, repo: str | None = None
) -> dict[str, Any]:
    """Client side, used by the git helper and the gh wrapper."""
    line = f"token {repo}\n".encode() if repo else b"token\n"
    return _request(socket_path, line, timeout)


def request_forge(socket_path: str, op: str, args: dict[str, Any]) -> dict[str, Any]:
    line = json.dumps({"op": op, "args": args}).encode()
    return _request(socket_path, b"forge " + line + b"\n", CLIENT_TIMEOUT)


def request_push_refs(
    socket_path: str, timeout: float = 30, scope: str = ""
) -> tuple[str, str, str, bool]:
    """The refs the broker lets this job's `git push` write and the
    repository it may write them to (an `owner/name`, a Solo Git directory,
    or "" for any), plus its scratch root
    ("" for none) and whether this broker explicitly permits job-branch push
    shorthand. Raises OSError or ValueError when the broker gives no such
    answer."""
    line = f"push {scope}\n".encode() if scope else b"push\n"
    answer = _request(socket_path, line, timeout)
    refs = answer.get("push_refs")
    repo = answer.get("push_repo")
    scratch = answer.get("push_scratch", "")
    shorthand = answer.get("push_shorthand", False)
    if not all(
        isinstance(value, str) for value in (refs, repo, scratch)
    ) or not isinstance(shorthand, bool):
        raise ValueError("no push allowance from the runner")
    return refs, repo, scratch, shorthand


def scoped_push_env(env: Mapping[str, str] | None, refs: str):
    """Environment for one runner-owned push outside the job branch."""
    return _PushScope(for_env(env), env, refs)


class _PushScope:
    """A random broker capability never placed in the agent environment."""

    def __init__(
        self, broker: TokenBroker | None, env: Mapping[str, str] | None, refs: str
    ):
        self.broker = broker
        self.env = None if env is None else dict(env)
        self.refs = refs
        self.token = ""

    def __enter__(self) -> dict[str, str] | None:
        if self.broker is not None:
            assert self.env is not None
            self.token = self.broker.grant_push_scope(self.refs)
            self.env["AUTOP_RUNNER_PUSH_SCOPE"] = self.token
        return self.env

    def __exit__(self, *_exc: object) -> None:
        if self.broker is not None:
            self.broker.revoke_push_scope(self.token)


def _request(socket_path: str, line: bytes, timeout: float) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        _connect(sock, socket_path, time.monotonic() + timeout)
        sock.sendall(line)
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf or b'{"error": "no answer from the runner"}')


def _connect(sock: socket.socket, socket_path: str, deadline: float) -> None:
    """A full listen backlog answers an AF_UNIX connect with EAGAIN rather
    than queueing it (Python raises `BlockingIOError` on a socket with a
    timeout): retry until the deadline. A missing socket still fails at once."""
    while True:
        try:
            sock.connect(socket_path)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
