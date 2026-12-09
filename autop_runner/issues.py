"""`autop issue`: file backlog work the way the Autop sweep consumes it.

Ported from the core's `scripts/add-task.sh` and `scripts/ensure-labels.sh`
(example-org/autopilot-core @9d8f280), the helpers the `add-autopilot-issue` skill drove.
Until the console grows its issue-creation chat (D94), this is the CLI half of
the public `autop-add-issue` skill from `autop-dev/skills`.

Runs as the *person* at the keyboard: every call goes through their own `gh`
login, which needs the `repo` and `project` scopes. Nothing here touches the
runner credential, the per-job publishing tokens, or the plane; the runner's
`gh` shim is only on a job's PATH, never on the user's.

What the sweep needs from an issue (atc `flows/boardrules.py`, `sweep.py`):
a card on the project's organisation board with `Status` = `Todo`; a `P0`-`P3`
label (the board's Priority field is cosmetic); native sub-issues for an epic
(one level); native "blocked by" links, which win over `Blocked-by:` body lines
(the body lines stay: epic finalize re-checks them). Changes from the core:

* `autop` replaces the `autopilot` label (atc `actions.py`, same meaning).
* The board must belong to the repo's organisation, and so must every parent
  and blocker (projects are organisation-bound); the core accepted any owner.
* `--parent` / `--blocked-by` write the native relationships here instead of
  leaving them to the skill's GraphQL calls.
* The composed body is at most 4,096 bytes (6,144 for an epic), checked before
  the first `gh` call.
* No per-org token profile (`gh-profiles.sh`): the person's `gh` is the only
  credential; there is no `AUTOPILOT_BOARD_TOKEN`.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence

from autop_runner.human_evidence import has_human_evidence

PRIORITIES = ("P0", "P1", "P2", "P3")
TODO = "Todo"
EXISTING_CARD_PHRASE = "content already exists in this project"
STORY_BODY_MAX = 4096
EPIC_BODY_MAX = 6144

# atc `flows/implement.py` SPEC_LINE, minus the `Spec: ` prefix.
SPEC_RE = re.compile(
    r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-fA-F]{40}:[^\s#]+\.md#user-story-[0-9]+$"
)
_REF_RE = re.compile(
    r"^(?:https://github\.com/)?(?:(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"
    r"(?:#|/issues/))?#?(?P<num>[0-9]+)$"
)
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BLOCKED_BY_LINE = re.compile(r"(?im)^blocked[- ]by:\s*(.+)$")
_USER_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")

# (name, color, description): `ensure-labels.sh`, renamed to `autop` like atc's
# own retro labels, plus `epic`, which the core applied without creating.
LABELS = (
    ("autop", "1d76db", "Worked by Autop / eligible for CI auto-fix"),
    ("epic", "3e4b9e", "Epic: parent of native sub-issues; never worked directly"),
    ("needs-human", "b60205", "Concrete human intervention required to resume"),
    (
        "human-task",
        "8250df",
        "Human-only step — Autop must NOT pick this; a person does it",
    ),
    (
        "blocked-on-question",
        "d4c5f9",
        "Autop asked a question on this issue — reply, then remove this label to resume",
    ),
    ("P0", "b60205", "Now / blocks others"),
    ("P1", "d93f0b", "High / foundations"),
    ("P2", "fbca04", "Medium / features"),
    ("P3", "0e8a16", "Low / tech-debt"),
    ("retro-proposal", "0e8a16", "Autop retrospective improvement proposal"),
    (
        "release-ready",
        "0e8a16",
        "Approved and held for its epic's release; no longer blocks",
    ),
)


class IssueError(Exception):
    """A refusal or a failed `gh` call; the message is safe to print."""


Run = Callable[[Sequence[str]], subprocess.CompletedProcess]


def _default_run(argv: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False)


@dataclasses.dataclass(frozen=True)
class Ref:
    repo: str
    number: int

    def __str__(self) -> str:
        return f"{self.repo}#{self.number}"

    @property
    def owner(self) -> str:
        return self.repo.split("/", 1)[0]

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/issues/{self.number}"


def parse_ref(text: str, default_repo: str | None = None) -> Ref:
    """`owner/repo#N`, `#N`/`N` (in `default_repo`) or an issue URL."""
    m = _REF_RE.match(text.strip())
    repo = m and (m.group("repo") or default_repo)
    if not m or not repo:
        raise IssueError(f"not an issue reference: {text!r} (use owner/repo#N)")
    return Ref(repo, int(m.group("num")))


def parse_board(text: str) -> tuple[str, int]:
    """`org/N` or `https://github.com/orgs/<org>/projects/<N>[/views/…]`."""
    m = re.match(
        r"^(?:https://github\.com/orgs/)?([A-Za-z0-9-]+)/(?:projects/)?([0-9]+)(?:/.*)?$",
        text.strip(),
    )
    if not m:
        raise IssueError(f"not a board: {text!r} (use <org>/<number> or the board URL)")
    return m.group(1), int(m.group(2))


@dataclasses.dataclass
class Gh:
    """The `gh` calls this module makes; `run` is the seam tests replace."""

    # Looked up per instance so tests can patch the module seam.
    run: Run = dataclasses.field(default_factory=lambda: _default_run)

    def call(self, *args: str) -> str:
        proc = self.run(["gh", *args])
        if proc.returncode != 0:
            # gh's stderr names the failure (scope, 404, validation) and holds
            # no token; the argv is ours and holds none either.
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise IssueError(
                f"gh {' '.join(args[:3])} failed: {detail[-1] if detail else proc.returncode}"
            )
        return proc.stdout

    def json(self, *args: str):
        out = self.call(*args)
        try:
            return json.loads(out)
        except ValueError as exc:
            raise IssueError(f"gh {' '.join(args[:3])}: unreadable output") from exc

    def issue_id(self, ref: Ref) -> int:
        """The numeric REST id the relationship endpoints take (not the number)."""
        return int(
            self.call("api", f"repos/{ref.repo}/issues/{ref.number}", "--jq", ".id")
        )

    def ensure_label(
        self, repo: str, name: str, color: str, desc: str, refresh: bool = True
    ) -> None:
        """Create, or (`refresh`) bring to this color/description; never fatal,
        as the core. `add` only creates, like `add-task.sh`: filing an issue must
        not recolour a label someone customised."""
        for verb in ("create", "edit") if refresh else ("create",):
            proc = self.run(
                [
                    "gh",
                    "label",
                    verb,
                    name,
                    "--repo",
                    repo,
                    "--color",
                    color,
                    "--description",
                    desc,
                ]
            )
            if proc.returncode == 0:
                return


def ensure_labels(gh: Gh, repos: Sequence[str], out=print) -> None:
    for repo in repos:
        _check_repo(repo)
        for name, color, desc in LABELS:
            gh.ensure_label(repo, name, color, desc)
        out(f"labels ensured: {repo}")


def _check_repo(repo: str) -> None:
    if not _REPO_RE.match(repo):
        raise IssueError(f"not a repository: {repo!r} (use owner/repo)")


def _same_org(what: str, ref_owner: str, org: str) -> None:
    if ref_owner.lower() != org.lower():
        raise IssueError(
            f"{what} is in {ref_owner!r}, but the board belongs to {org!r}: an "
            "Autop project lives in one organisation"
        )


@dataclasses.dataclass(frozen=True)
class NewIssue:
    repo: str
    title: str
    body: str
    priority: str
    board: tuple[str, int]
    spec: str | None = None
    epic: bool = False
    human: bool = False
    parent: str | None = None
    blocked_by: tuple[str, ...] = ()
    assignees: tuple[str, ...] = ("@me",)


def compose_body(
    body: str, spec: str | None, blockers: Sequence[Ref], repo: str
) -> str:
    """The body plus a `Spec:` line and one `Blocked-by:` line per blocker, each
    only when the body does not already carry it (as `add-task.sh --spec`)."""
    text = body.rstrip("\n")
    if spec and not re.search(r"(?m)^Spec:", text):
        text += f"\n\nSpec: {spec}"
    present = {
        str(parse_ref(tok, repo))
        for line in _BLOCKED_BY_LINE.findall(text)
        for tok in re.split(r"[,\s]+", line.strip())
        if _REF_RE.match(tok)
    }
    missing = [b for b in blockers if str(b) not in present]
    if missing:
        text += "\n\n" + "\n".join(
            f"Blocked-by: {f'#{b.number}' if b.repo == repo else b}" for b in missing
        )
    return text + "\n"


def add(gh: Gh, req: NewIssue, out=print) -> Ref:
    """Create the issue, label it, put it on the board as Todo, link it.

    Every argument is validated before the first write, so a refusal files
    nothing. After the issue exists, a failure names the issue URL and the
    step that did not happen: a retry must not file it twice.
    """
    _check_repo(req.repo)
    if req.human and not has_human_evidence(req.body):
        raise IssueError(
            "--human requires ## Human intervention with Action, "
            "Why automation cannot, Evidence, and Resume when bullets"
        )
    if req.priority not in PRIORITIES:
        raise IssueError(f"priority must be one of {', '.join(PRIORITIES)}")
    if req.spec and not SPEC_RE.match(req.spec):
        raise IssueError(
            "--spec must look like owner/<control-repo>@<40-hex sha>:"
            "specs/NNN-slug/spec.md#user-story-N"
        )
    org, number = req.board
    _same_org(f"repository {req.repo}", req.repo.split("/")[0], org)
    if req.spec:
        _same_org("the spec's control repo", req.spec.split("/")[0], org)
    parent = parse_ref(req.parent, req.repo) if req.parent else None
    if parent:
        _same_org(f"parent {parent}", parent.owner, org)
    blockers = [parse_ref(b, req.repo) for b in req.blocked_by]
    for b in blockers:
        _same_org(f"blocker {b}", b.owner, org)

    final = compose_body(req.body, req.spec, blockers, req.repo)
    limit = EPIC_BODY_MAX if req.epic else STORY_BODY_MAX
    size = len(final.encode())
    if size > limit:
        kind = "an epic" if req.epic else "a story"
        raise IssueError(
            f"body is {size} bytes after the Spec:/Blocked-by: lines; "
            f"the ceiling is {limit} bytes for {kind}. Keep the issue a short "
            "brief and the detail in the pinned spec."
        )

    project = gh.json(
        "project", "view", str(number), "--owner", org, "--format", "json"
    )
    # A token that cannot see the org's boards gets rc=0 and an empty id from
    # `project view` (core comment); refuse before filing anything.
    project_id = (project or {}).get("id")
    if not project_id:
        raise IssueError(
            f"board {org}/{number} is not visible to your gh login "
            "(run `gh auth refresh -s project`, or check the number)"
        )
    fields = gh.json(
        "project", "field-list", str(number), "--owner", org, "--format", "json"
    )
    status_field, todo = _option(fields, "Status", TODO)
    if not (status_field and todo):
        raise IssueError(
            f"board {org}/{number} has no Status field with a {TODO!r} option; "
            "Autop's sweep only picks Todo cards"
        )
    prio_field, prio_opt = _option(fields, "Priority", req.priority)
    if parent:
        gh.issue_id(parent)  # it exists and is visible, before anything is filed
    blocker_ids = [(b, gh.issue_id(b)) for b in blockers]

    labels = ["autop", req.priority]
    if req.epic:
        labels.append("epic")
    if req.human:
        labels.append("human-task")
    for name, color, desc in LABELS:
        if name in labels:
            gh.ensure_label(req.repo, name, color, desc, refresh=False)

    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(final)
        body_path = pathlib.Path(fh.name)
    try:
        url = (
            gh.call(
                "issue",
                "create",
                "--repo",
                req.repo,
                "--title",
                req.title,
                "--body-file",
                str(body_path),
                *(("--assignee", ",".join(req.assignees)) if req.assignees else ()),
                *(a for n in labels for a in ("--label", n)),
            )
            .strip()
            .splitlines()[-1]
        )
    finally:
        body_path.unlink(missing_ok=True)
    ref = parse_ref(url)
    out(f"created {url}")

    def step(what: str, fn: Callable[[], object], recover=None) -> None:
        try:
            fn()
        except IssueError as exc:
            if recover and recover(exc):
                return
            raise IssueError(f"{url} was filed, but {what} failed: {exc}") from exc

    item: dict = {}
    existing_status: str | None = None

    def recover_existing_card(exc: IssueError) -> bool:
        nonlocal existing_status
        if (
            EXISTING_CARD_PHRASE not in str(exc).lower()
            or (card := _existing_card(gh, ref, project_id)) is None
        ):
            return False
        item["id"], existing_status = card
        return True

    step(
        "adding it to the board",
        lambda: item.update(
            gh.json(
                "project",
                "item-add",
                str(number),
                "--owner",
                org,
                "--url",
                url,
                "--format",
                "json",
            )
        ),
        recover_existing_card,
    )
    if existing_status and existing_status != TODO:
        out(
            "  note: card already on the board with "
            f"Status={existing_status}; left as is"
        )
    elif not existing_status:
        step(
            f"setting Status={TODO}",
            lambda: _set(gh, project_id, item["id"], status_field, todo),
        )
    if prio_field and prio_opt:
        step(
            f"setting Priority={req.priority}",
            lambda: _set(gh, project_id, item["id"], prio_field, prio_opt),
        )
    else:
        out(f"  note: no Priority option {req.priority!r} on the board (label set)")
    out(
        f"  board {org}/{number}: Status={existing_status or TODO}, "
        f"labels {', '.join(labels)}"
    )
    if parent:
        step(f"attaching it to {parent}", lambda: link_parent(gh, parent, ref))
        out(f"  sub-issue of {parent}")
    for b, bid in blocker_ids:
        step(f"linking blocked-by {b}", lambda b=b, bid=bid: link_blocker(gh, ref, bid))
        out(f"  blocked by {b}")
    return ref


def _existing_card(gh: Gh, ref: Ref, project_id: str) -> tuple[str, str] | None:
    query = """query($owner:String!,$name:String!,$number:Int!){
 repository(owner:$owner,name:$name){issue(number:$number){projectItems(first:100){
  nodes{id project{id} fieldValueByName(name:"Status"){
   ... on ProjectV2ItemFieldSingleSelectValue{name}}}}}}}
"""
    try:
        args = ["api", "graphql", "-f", f"query={query}"]
        args.extend(
            ("-f", f"owner={ref.owner}", "-f", f"name={ref.repo.split('/', 1)[1]}")
        )
        answer = gh.json(*args, "-F", f"number={ref.number}")
        nodes = answer["data"]["repository"]["issue"]["projectItems"]["nodes"]
        for node in nodes:
            if node["project"]["id"] != project_id:
                continue
            value = node["fieldValueByName"]
            status = "" if value is None else value["name"]
            if not isinstance(node["id"], str) or not isinstance(status, str):
                return None
            return node["id"], status
    except (IssueError, KeyError, TypeError):
        return None
    return None


def _option(fields, field: str, option: str) -> tuple[str | None, str | None]:
    for f in (fields or {}).get("fields", []):
        if f.get("name") == field:
            for o in f.get("options") or []:
                if o.get("name") == option:
                    return f["id"], o["id"]
            return f["id"], None
    return None, None


def _set(gh: Gh, project_id: str, item_id: str, field_id: str, option_id: str) -> None:
    gh.call(
        "project",
        "item-edit",
        "--project-id",
        project_id,
        "--id",
        item_id,
        "--field-id",
        field_id,
        "--single-select-option-id",
        option_id,
    )


def link_parent(gh: Gh, parent: Ref, child: Ref) -> None:
    """Native sub-issue. One level only: atc re-parents deeper ones anyway."""
    gh.call(
        "api",
        "-X",
        "POST",
        f"repos/{parent.repo}/issues/{parent.number}/sub_issues",
        "-F",
        f"sub_issue_id={gh.issue_id(child)}",
    )


def link_blocker(gh: Gh, issue: Ref, blocker_id: int) -> None:
    """Native "blocked by": the sweep reads these first (atc `boardsnap.py`)."""
    gh.call(
        "api",
        "-X",
        "POST",
        f"repos/{issue.repo}/issues/{issue.number}/dependencies/blocked_by",
        "-F",
        f"issue_id={blocker_id}",
    )


def link(
    gh: Gh, issue: str, parent: str | None, blocked_by: Sequence[str], out=print
) -> None:
    """Relationships for an issue that already exists (a retry after a partial
    `add`, or an epic assembled from existing issues)."""
    ref = parse_ref(issue)
    parent_ref = parse_ref(parent, ref.repo) if parent else None
    blockers = [parse_ref(b, ref.repo) for b in blocked_by]
    for other in [parent_ref, *blockers]:
        if other:
            _same_org(str(other), other.owner, ref.owner)
    if not parent_ref and not blockers:
        raise IssueError("nothing to link: pass --parent and/or --blocked-by")
    if parent_ref:
        link_parent(gh, parent_ref, ref)
        out(f"{ref}: sub-issue of {parent_ref}")
    for b in blockers:
        link_blocker(gh, ref, gh.issue_id(b))
        out(f"{ref}: blocked by {b}")


def sub_issues(gh: Gh, epic: str) -> list[str]:
    """The epic's native sub-issues as `owner/repo#N`, for the skill's check."""
    ref = parse_ref(epic)
    rows = gh.json(
        "api",
        "--paginate",
        "--slurp",
        f"repos/{ref.repo}/issues/{ref.number}/sub_issues?per_page=100",
    )
    # --slurp wraps the pages in one array.
    return [
        f"{r['repository_url'].split('/repos/', 1)[1]}#{r['number']}"
        for page in rows or []
        for r in page
    ]


def main(args, gh: Gh | None = None) -> int:
    """`autop issue …` dispatch; returns the exit code."""
    gh = gh or Gh()
    try:
        if args.issue_command == "add":
            if args.assignee and args.no_assignee:
                raise IssueError("--assignee and --no-assignee are exclusive")
            assignees = ("@me",)
            if args.no_assignee:
                assignees = ()
            elif args.assignee:
                if not all(
                    _USER_LOGIN.fullmatch(login.removeprefix("@"))
                    for login in args.assignee
                ):
                    raise IssueError(
                        "--assignee must be a GitHub user login of 1-39 letters, "
                        "digits, or hyphens"
                    )
                assignees = tuple(
                    login if login == "@me" else login.removeprefix("@")
                    for login in args.assignee
                )
            body = (
                sys.stdin.read()
                if args.body_file == "-"
                else pathlib.Path(args.body_file).read_text()
            )
            add(
                gh,
                NewIssue(
                    repo=args.repo,
                    title=args.title,
                    body=body,
                    priority=args.priority,
                    board=parse_board(args.board),
                    spec=args.spec,
                    epic=args.epic,
                    human=args.human,
                    parent=args.parent,
                    blocked_by=tuple(args.blocked_by or ()),
                    assignees=assignees,
                ),
            )
        elif args.issue_command == "link":
            link(gh, args.issue, args.parent, args.blocked_by or ())
        elif args.issue_command == "labels":
            ensure_labels(gh, args.repos)
        elif args.issue_command == "subs":
            for r in sub_issues(gh, args.epic):
                print(r)
    except (IssueError, OSError) as exc:
        print(f"issue: {exc}", file=sys.stderr)
        return 1
    return 0
