"""`reap_worktrees`: remove this runner's finished and stalled worktrees of
one repository (spec 306, adapted to Autop; D94 item 4: "most important:
remove stalled, unused worktrees").

The plane queues one job per (runner, repo) at a slow cadence, addressed to
this runner (`packet.runner_id`) and offered only at protocol 5
(`packet.min_protocol`). It carries what only GitHub knows, read by the
plane — `packet.reap.prs` (branch → the newest PR's number, state
open/merged/closed and head SHA) and `closed_issues` — and, refreshed at
claim, `busy_branches`: branches a live or queued job, or a pending
exact-SHA credential recovery, still needs. The runner reads only git; the
plane also never runs another job of this repo on this runner while the reap
holds its lease (`LeaseStore.claim_next`), so a worktree cannot be handed to
a job mid-pass. The in-process busy set is re-checked under the repo lock
before every effect all the same.

Each `<repo>--<slug>` sibling worktree is classified (`reap_inspect` reads):

* **Finished** — its PR is merged or closed (or, with no PR, its
  `feat/issue-N` issue is closed), the tree is clean and the local tip is
  on GitHub (on an origin branch, equal to the PR's recorded head, or an
  ancestor of `refs/pull/<n>/head`, which survives the squash-merge branch
  deletion that made the core's reaper dead): removed now.
* **Stalled** — untouched for `AUTOP_REAP_IDLE_DAYS` (default 7), clean and
  published the same way, whatever its PR state: removed. An open PR whose
  head holds the tip loses nothing; its next job re-creates the worktree.
* **Unpublished** — uncommitted changes or commits GitHub does not have:
  never deleted while recent. Once stalled, the work is committed (if
  dirty) and pushed, never forced, to `attempt-preserve/<branch>-<sha12>`
  (the core's preservation namespace, D42: the feature branch itself is
  never pushed or deleted), the push is proven with `ls-remote`, and only
  then is the tree removed. Any failure keeps the tree with its reason.
* **Kept** — locked, busy, needed by a job, ignored files `git add` could
  not preserve (a `.env`), unreadable state, or recent work.

Removing means `git worktree remove --force` and `git branch -D` on the
local branch; a remote branch is never touched. Stale registrations of
vanished directories are pruned (`git worktree prune`). The report names
worktrees by directory name only (no absolute paths) and bounds every list;
git's error text is redacted and has the repos directory masked.
"""

from __future__ import annotations

import collections
import dataclasses
import logging
import os
import pathlib
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

from autop_runner import gitenv
from autop_runner.config import RunnerConfig
from autop_runner.credentials.broker import TokenBroker
from autop_runner.credentials.env import job_env
from autop_runner.executor import flowkit, gitops, read_repos
from autop_runner.executor import reap_inspect as inspect
from autop_runner.executor.diagnostics import redact_diagnostic
from autop_runner.executor.settings import RuntimeSettings
from autop_runner.worker import Executor, LeaseSession, Outcome

log = logging.getLogger("autop.runner.reap")

KIND = "reap_worktrees"
DAY = 86_400.0
# Report bounds: counts are always exact; each list keeps its first entries.
MAX_LISTED = 100
# One pass inspects at most this many sibling worktrees; the rest wait for
# the next job (the plane's cadence), so a huge backlog cannot pin a lease.
MAX_SCANNED = 400
PRESERVE_TIMEOUT_SECONDS = 300
PRESERVE_MESSAGE = (
    "chore(wip): preserve stalled worktree {name}\n\n"
    "Autop's worktree reaper found this worktree untouched for {days} days "
    "with work GitHub did not have, and saved it here before removing the "
    "local copy. UNVERIFIED: no gate is known to have passed against it."
)
_ISSUE_BRANCH = re.compile(r"feat/issue-([1-9][0-9]*)$")
_TERMINAL = {"merged": "merged", "closed": "closed"}


@dataclasses.dataclass
class Report:
    scanned: int = 0
    pruned: int = 0
    truncated: bool = False
    aborted: bool = False
    removed: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    preserved: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    kept: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {
            "scanned": self.scanned,
            "removed": len(self.removed),
            "preserved": len(self.preserved),
            "kept": len(self.kept),
            "pruned": self.pruned,
        }

    def kept_reasons(self) -> dict[str, int]:
        return dict(collections.Counter(k["reason"] for k in self.kept))

    def summary(self) -> str:
        c = self.counts()
        reasons = ", ".join(f"{r}: {n}" for r, n in sorted(self.kept_reasons().items()))
        text = (
            f"removed {c['removed']}; preserved and removed {c['preserved']}; "
            f"kept {c['kept']}"
            + (f" ({reasons})" if reasons else "")
            + f"; pruned {c['pruned']}"
        )
        if self.truncated:
            text += f"; stopped after {MAX_SCANNED} worktrees"
        if self.aborted:
            text += "; stopped early"
        return text[:500]

    def to_wire(self) -> dict[str, Any]:
        return {
            "counts": self.counts(),
            "kept_reasons": self.kept_reasons(),
            "removed": self.removed[:MAX_LISTED],
            "preserved": self.preserved[:MAX_LISTED],
            "kept": self.kept[:MAX_LISTED],
            "truncated": self.truncated,
            "aborted": self.aborted,
        }


class Reaper:
    def __init__(
        self,
        session: LeaseSession,
        repo: str,
        repo_dir: pathlib.Path,
        env: dict,
        settings: RuntimeSettings,
        clock: Callable[[], float],
    ):
        self.session = session
        self.repo = repo
        self.repo_dir = repo_dir
        self.env = env
        self.idle_days = settings.reap_idle_days
        self.clock = clock
        self.sink = session.sink()
        data = (session.job.get("packet") or {}).get("reap") or {}
        prs = data.get("prs")
        self.prs: Mapping[str, Any] = prs if isinstance(prs, Mapping) else {}
        self.closed_issues = {
            int(n) for n in data.get("closed_issues") or () if str(n).isdigit()
        }
        self.busy = {str(b) for b in data.get("busy_branches") or () if b}
        self.report = Report()
        # Git error text is redacted and never carries the machine's layout:
        # the repos directory and the home directory are masked.
        home = os.path.expanduser("~")
        self._mask = sorted(
            {
                (str(repo_dir.parent), "<repos>"),
                (os.path.realpath(repo_dir.parent), "<repos>"),
                (home, "~"),
            },
            key=lambda pair: len(pair[0]),
            reverse=True,
        )

    # ── the pass ─────────────────────────────────────────────────────────────

    def run(self) -> Outcome:
        self.sink.activity(f"reaping worktrees of {self.repo}")
        with gitops.repo_lock(self.repo_dir):
            # One refresh for the pass, pruned: a remote-tracking ref of a
            # branch GitHub deleted must not count as a home for its commits.
            fetched = self._git(["fetch", "--prune", "--no-tags", "origin"])
            if fetched.returncode:
                return self._outcome(
                    "failed", f"could not refresh origin: {self._scrub(fetched.stderr)}"
                )
            before = inspect.list_worktrees(self.repo_dir, self.env) or []
            stale = sum(1 for wt in before if wt.prunable or not wt.path.exists())
            if stale and self._git(["worktree", "prune"]).returncode == 0:
                self.report.pruned = stale
            worktrees = inspect.list_worktrees(self.repo_dir, self.env)
        if worktrees is None:
            return self._outcome("failed", "could not list worktrees")
        for wt in worktrees:
            if not inspect.is_sibling(self.repo_dir, wt.path):
                continue
            if self.session.abort.is_set():
                self.report.aborted = True
                break
            if self.report.scanned >= MAX_SCANNED:
                self.report.truncated = True
                break
            self.report.scanned += 1
            try:
                self._reap(wt)
            except gitenv.UnsafeRepositoryConfig:
                raise
            except Exception as exc:  # one tree's surprise never ends the pass
                log.exception("reap: %s failed", wt.path.name)
                self._keep(wt, f"error: {type(exc).__name__}")
        if self.report.aborted:
            return self._outcome("failed", "stopped early", cancelled=True)
        return self._outcome("succeeded")

    def _reap(self, wt: inspect.Worktree) -> None:
        if wt.locked:
            return self._keep(wt, "locked")
        if (wt.branch and wt.branch in self.busy) or gitops.is_busy(wt.path):
            return self._keep(wt, "live job")
        if not wt.path.is_dir():
            return self._keep(wt, "missing directory")
        tip = wt.head
        if not inspect.valid_sha(tip):
            return self._keep(wt, "unreadable HEAD")
        tree = inspect.tree_state(wt.path, self.env)
        if tree is None:
            return self._keep(wt, "unreadable status")
        if tree.material:
            return self._keep(wt, "ignored local files")
        activity = inspect.last_activity(wt.path, tree, self.env)
        if activity is None:
            return self._keep(wt, "unreadable HEAD")
        idle = max(0.0, (self.clock() - activity) / DAY)
        stale = idle >= self.idle_days
        pr = self._pr(wt.branch)
        terminal = _TERMINAL.get(str((pr or {}).get("state") or ""))
        if pr is None and self._issue_closed(wt.branch):
            terminal = "issue closed"
        facts = {"idle_days": int(idle), **({"pr": pr["number"]} if pr else {})}
        if tree.dirty:
            if stale:
                return self._preserve(wt, tip, tree, idle, facts)
            return self._keep(wt, "uncommitted changes", **facts)
        published = self._published(tip, pr)
        if published is None:
            return self._keep(wt, "could not check remote state", **facts)
        if published and (terminal or stale):
            return self._remove(wt, tip, terminal or "stalled", **facts)
        if published:
            return self._keep(wt, "recently used", **facts)
        if stale:
            return self._preserve(wt, tip, tree, idle, facts)
        return self._keep(
            wt,
            "commits absent from its PR" if terminal else "unpushed commits",
            **facts,
        )

    # ── proofs ───────────────────────────────────────────────────────────────

    def _pr(self, branch: str) -> dict[str, Any] | None:
        raw = self.prs.get(branch) if branch else None
        if not isinstance(raw, Mapping):
            return None
        try:
            number = int(raw.get("number") or 0)
        except (TypeError, ValueError):
            return None
        if number <= 0:
            return None
        return {
            "number": number,
            "state": str(raw.get("state") or ""),
            "head_sha": str(raw.get("head_sha") or "").lower(),
        }

    def _issue_closed(self, branch: str) -> bool:
        m = _ISSUE_BRANCH.fullmatch(branch or "")
        return bool(m) and int(m.group(1)) in self.closed_issues

    def _published(self, tip: str, pr: dict[str, Any] | None) -> bool | None:
        """Every commit of `tip` is on GitHub: on an origin branch, or in the
        PR's recorded head. None when either check could not answer."""
        missing = inspect.unpublished_count(self.repo_dir, tip, self.env)
        if missing is None:
            return None
        if missing == 0:
            return True
        if pr is None:
            return False
        with gitops.repo_lock(self.repo_dir):  # FETCH_HEAD is the clone's
            return inspect.contained_in_pr(self.repo_dir, tip, pr, self.env)

    # ── effects ──────────────────────────────────────────────────────────────

    def _preserve(
        self,
        wt: inspect.Worktree,
        tip: str,
        tree: inspect.TreeState,
        idle: float,
        facts: dict[str, Any],
    ) -> None:
        if tree.scratch:
            # `git add -A` would commit unignored scratch (a `.venv/`) into
            # the preservation branch; a human decides.
            return self._keep(wt, "unignored scratch files", **facts)
        label = wt.branch or wt.path.name.removeprefix(f"{self.repo_dir.name}--")
        ref = gitops.preserve_ref_name(label, tip)
        if ref is None:
            return self._keep(wt, "no preservation name", **facts)
        with gitops.repo_lock(self.repo_dir):
            if gitops.is_busy(wt.path):
                return self._keep(wt, "live job", **facts)
            if inspect.current_head(wt.path, self.env) != tip:
                return self._keep(wt, "changed during the pass", **facts)
            if self.session.abort.is_set():
                self.report.aborted = True
                return self._keep(wt, "stopped early", **facts)
            m = _ISSUE_BRANCH.fullmatch(wt.branch or "")
            pushed = gitops.preserve_unpublished_work(
                self.repo,
                int(m.group(1)) if m else 0,
                wt.branch or "HEAD",
                wt.path,
                env=self.env,
                timeout_seconds=PRESERVE_TIMEOUT_SECONDS,
                remote_branch=ref,
                message=PRESERVE_MESSAGE.format(name=wt.path.name, days=int(idle)),
            )
            if pushed is None:
                return self._keep(wt, "preservation push failed", **facts)
            head = inspect.current_head(wt.path, self.env)
            remote = gitops.origin_branch_sha(self.repo_dir, ref, env=self.env)
            if not head or remote != head:
                # Removal needs the proof, not the push's exit code.
                return self._keep(wt, "preservation not proven", **facts)
            after = inspect.tree_state(wt.path, self.env)
            if after is None or not after.clean:
                return self._keep(wt, "changed during the pass", **facts)
            self._remove(wt, head, "stalled", preserved_as=ref, **facts)

    def _remove(
        self,
        wt: inspect.Worktree,
        expected: str,
        reason: str,
        *,
        preserved_as: str = "",
        **facts: Any,
    ) -> None:
        with gitops.repo_lock(self.repo_dir):
            # Re-validated under the lock, immediately before the forced
            # removal (spec 306 FR-011): nothing may have started using it.
            if gitops.is_busy(wt.path):
                return self._keep(wt, "live job", **facts)
            if inspect.current_head(wt.path, self.env) != expected:
                return self._keep(wt, "changed during the pass", **facts)
            now = inspect.tree_state(wt.path, self.env)
            if now is None or not now.clean:
                return self._keep(wt, "changed during the pass", **facts)
            removed = self._git(["worktree", "remove", "--force", str(wt.path)])
            if removed.returncode:
                return self._keep(
                    wt,
                    "git worktree remove failed",
                    error=self._scrub(removed.stderr),
                    **facts,
                )
            entry = self._entry(wt, reason, **facts)
            if wt.branch:
                deleted = self._git(["branch", "-D", wt.branch])
                if deleted.returncode:
                    entry["branch_kept"] = self._scrub(deleted.stderr)
        if preserved_as:
            entry["preserved_as"] = preserved_as
            self.report.preserved.append(entry)
            self.sink.activity(f"preserved {wt.path.name} as {preserved_as}; removed")
        else:
            self.report.removed.append(entry)
            self.sink.activity(f"removed {wt.path.name} ({reason})")

    # ── plumbing ─────────────────────────────────────────────────────────────

    def _keep(self, wt: inspect.Worktree, reason: str, **facts: Any) -> None:
        self.report.kept.append(self._entry(wt, reason, **facts))

    @staticmethod
    def _entry(wt: inspect.Worktree, reason: str, **facts: Any) -> dict[str, Any]:
        return {
            "worktree": wt.path.name,
            "branch": wt.branch or "(detached)",
            "reason": reason,
            **facts,
        }

    def _git(self, args: list[str]):
        return gitops.sh(["git", *args], cwd=str(self.repo_dir), env=self.env)

    def _scrub(self, text: str | None) -> str:
        out = redact_diagnostic(text or "")
        for prefix, shown in self._mask:
            if prefix and prefix != "/":
                out = out.replace(prefix, shown)
        return " ".join(out.split())[:200]

    def _outcome(self, state: str, error: str = "", *, cancelled=False) -> Outcome:
        detail: dict[str, Any] = {"reap": self.report.to_wire()}
        note = self.report.summary()
        if error:
            note = f"{error}; {note}"
            detail["error"] = error[:300]
        detail["note"] = note[:500]
        if cancelled:
            detail["cancelled"] = True
        effect_free = not (self.report.removed or self.report.preserved)
        return Outcome(state, detail, effect_free=effect_free)


def make_reap_worktrees_executor(
    config: RunnerConfig,
    settings: RuntimeSettings,
    base_env: Mapping[str, str] | None = None,
    *,
    clock: Callable[[], float] = time.time,
) -> Executor:
    """`clock` is injectable so tests can age worktrees without touching
    file times."""

    def execute(session: LeaseSession) -> Outcome:
        repo, repo_dir, refused = flowkit.clone_for(config, session)
        if refused is not None:
            return refused
        with TokenBroker(session.client, session.job, on_stale=session.lose) as broker:
            env = job_env(broker, base_env)
            read_repos.sweep_orphans(repo_dir, env)
            # Never let the pass's own `git status` refresh (and so re-date)
            # the index: see `reap_inspect`.
            env["GIT_OPTIONAL_LOCKS"] = "0"
            return Reaper(session, repo, repo_dir, env, settings, clock).run()

    return execute
