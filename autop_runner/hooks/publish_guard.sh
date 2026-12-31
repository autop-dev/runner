#!/bin/sh
# Stop-hook guard: refuse to end a headless run that still holds unpublished work.
#
# Why this exists as a hook and not another line of prompt: three separate
# prompt strings already tell agents never to end while waiting on background
# work (CODING_CONTRACT, IMPLEMENT_CONTRACT, and the publication-resume prompt),
# and 29 sessions in five days ended exactly that way anyway — "running pnpm ac
# in the background now, I'll pick up once it completes". Interactively that is
# correct; under `claude -p` ending the turn ends the process, the background
# job dies, and the worktree is abandoned. A Stop hook is the only place the
# runtime can say "no, you are not done".
#
# Contract: stdin is the hook payload JSON; stdout is a hook decision.
#   {"decision":"block","reason":...}  -> the model keeps working
#   {}                                 -> the stop proceeds
#
# Fails OPEN in every uncertain case. A guard that traps an agent forever is a
# worse outage than the bug it prevents, so anything unexpected — not a git
# repo, git error, unreadable payload, budget exhausted — lets the stop through
# and leaves the dispatcher's deterministic preservation to catch the work.
set -u

MAX_BLOCKS="${AUTOP_PUBLISH_GUARD_MAX_BLOCKS:-3}"
allow() { printf '{}\n'; exit 0; }

payload=$(cat 2>/dev/null || printf '')
dir="${CLAUDE_PROJECT_DIR:-$PWD}"

git -C "$dir" rev-parse --is-inside-work-tree >/dev/null 2>&1 || allow

# Uncommitted changes, or commits the remote has never seen. Either one means
# ending now loses work: worktrees are disposable and get pruned.
dirty=$(git -C "$dir" status --porcelain 2>/dev/null) || allow
unpushed=$(git -C "$dir" rev-list --count '@{upstream}..HEAD' 2>/dev/null) || unpushed=""
if [ -z "$unpushed" ]; then
    # No upstream yet (branch never pushed). Compare against the default base
    # so a brand-new branch with commits still counts as unpublished.
    base=$(git -C "$dir" symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null || printf 'origin/main')
    unpushed=$(git -C "$dir" rev-list --count "$base..HEAD" 2>/dev/null) || unpushed=0
fi
[ -n "$dirty" ] || [ "${unpushed:-0}" -gt 0 ] 2>/dev/null || allow

# Bound the blocking. An agent that cannot finish must still be allowed to end
# so the job completes and the receiver can preserve the branch itself.
session=$(printf '%s' "$payload" | sed -n 's/.*"session_id"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
[ -n "$session" ] || session="nosession"
counter="${TMPDIR:-/tmp}/autop-stopguard-$(printf '%s' "$session" | tr -c 'A-Za-z0-9._-' '_')"
count=$(cat "$counter" 2>/dev/null || printf '0')
case "$count" in *[!0-9]*) count=0 ;; esac
count=$((count + 1))
printf '%s' "$count" > "$counter" 2>/dev/null || allow
[ "$count" -le "$MAX_BLOCKS" ] || allow

# Snapshot BEFORE blocking, because blocking is itself a hazard: told "you have
# unpublished work, you may not stop", an agent's cheapest escape is to delete
# it. That is exactly what happened the first time this guard ran end-to-end —
# `rm feature.txt` followed by "working tree is clean, nothing to publish". A
# lost worktree is recoverable; a deleted file is not.
#
# Snapshot via a temporary index, so untracked files are included and neither
# the working tree, the real index, nor HEAD is touched. The agent cannot see
# it and cannot trip over it; a human recovers with
#   git log refs/autop/wip/<session>
snap_ref="refs/autop/wip/$(printf '%s' "$session" | tr -c 'A-Za-z0-9._-' '_')"
snap_index="${TMPDIR:-/tmp}/autop-stopguard-index-$$"
rm -f "$snap_index"
if GIT_INDEX_FILE="$snap_index" git -C "$dir" add -A >/dev/null 2>&1; then
    tree=$(GIT_INDEX_FILE="$snap_index" git -C "$dir" write-tree 2>/dev/null || printf '')
    if [ -n "$tree" ]; then
        head_sha=$(git -C "$dir" rev-parse --verify HEAD 2>/dev/null || printf '')
        if [ -n "$head_sha" ]; then
            snap=$(git -C "$dir" commit-tree "$tree" -p "$head_sha" \
                -m "autop: stop-guard snapshot (unpublished work)" 2>/dev/null || printf '')
        else
            snap=$(git -C "$dir" commit-tree "$tree" \
                -m "autop: stop-guard snapshot (unpublished work)" 2>/dev/null || printf '')
        fi
        [ -n "$snap" ] && git -C "$dir" update-ref "$snap_ref" "$snap" 2>/dev/null
    fi
fi
rm -f "$snap_index"

completion="Open the PR (draft is the expected state for implement) with the required label, or — if there is genuinely nothing to publish — say so explicitly and stop again."
if [ "${AUTOP_SOLO_IMPLEMENT:-}" = "1" ]; then
    completion="Write .autop/pr.md for the runner to publish after verifying the push."
fi

reason="STOP BLOCKED — this run still holds unpublished work and headless runs do not resume.

Uncommitted files: $(printf '%s\n' "$dirty" | grep -c . 2>/dev/null || printf '0')
Unpushed commits: ${unpushed:-0}

Ending now destroys it: this worktree is disposable, and any command you left running in the background dies with this process. There is no later notification and no re-invocation — 'I'll pick this up when it completes' never happens here.

Finish it in THIS run:
  1. If a gate is still running, poll it to completion with BashOutput now. Do not wait on a notification.
  2. Commit the work on this branch and push it.
  3. $completion

NEVER satisfy this check by destroying work. Do not rm, git checkout --, git restore, git stash, git reset, or clean anything to make the tree look clean. A file you did not create is not yours to delete: commit it. If you believe the change is genuinely unwanted, say so in your final message and stop — do not delete it.

Your work is snapshotted at ${snap_ref} regardless, so deletion gains nothing.
This guard allows the stop after ${MAX_BLOCKS} attempts so the job can complete either way."

# Emit JSON with the reason safely encoded: python if available (it is, the
# receiver runs on it), else a minimal fallback that strips the detail rather
# than risk emitting invalid JSON, which the runtime would treat as no decision.
if command -v python3 >/dev/null 2>&1; then
    REASON="$reason" python3 -c 'import json,os;print(json.dumps({"decision":"block","reason":os.environ["REASON"]}))'
elif [ "${AUTOP_SOLO_IMPLEMENT:-}" = "1" ]; then
    printf '{"decision":"block","reason":"STOP BLOCKED - unpublished work remains. Finish the gates, commit, push, and write .autop/pr.md."}\n'
else
    printf '{"decision":"block","reason":"STOP BLOCKED - unpublished work remains. Poll any background gate to completion, commit, push, and open the PR in this run."}\n'
fi
exit 0
