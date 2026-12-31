#!/usr/bin/env bash
# Apply a PR and gate it, in one command.
#
#   scripts/merge_pr.sh <pr-id|nevent>            apply onto master, gate, push, publish the record
#   scripts/merge_pr.sh <pr-id|nevent> --check    apply and gate only, never push
#   scripts/merge_pr.sh <pr-id|nevent> --tip <sha>   check that <sha> is the revision approved
#
# Exit: 0 applied (or would), 1 conflict, 2 gate failure, 3 usage/state error,
#       4 a card workspace (not the operator's), 5 the live checkout moved,
#       6 a commit does not say which card wrote it, 7 the card is not in review or done,
#       8 merged, but the applied record (kind-1631) did not publish,
#       9 no approved verdict from a permitted reviewer covering this tip, or the tip's
#         workflows are not green (red, cancelled, still running, or no result for it),
#      10 merged and applied, but the resolved record (kind-1631) for an issue the card
#         came from did not publish, or the comment on that issue did not.
#
# Exit 1 is a conflict *after* the three-way retry below: a proposal whose patches apply
# textually is applied as it is, and one whose hunks no longer apply is replayed with
# `git am -3` before it counts as a conflict -- as is a retry that could not run at all,
# because both end at the same person. Two cards that both append a section to
# `docs/decisions.md` land with both sections instead of needing one.
#
# Why by PR id and not by branch: this repository's remote is an ngit remote, and a
# fetch prunes `pr/*` refs back to `master`. `git merge origin/pr/...` therefore fails
# with "not something we can merge" however cleanly the PR would apply; the patches
# ride on the PR event, so `ngit pr apply` is the only reliable route.
#
# Why a script at all: doing this by hand is a dozen tool round-trips per PR — a
# status lookup, a worktree, a merge, two gate runs, a push — each one re-sending the
# agent's whole context. One command, a few lines of output, same result.
#
# Why it publishes a kind-1631 after the push: `ngit pr apply` replays the proposal's
# patches as NEW commits, so the proposal's commits never become ancestors of master and
# ngit never infers `applied`. Without the status the content is in and the PR still reads
# `open`, and a board card guarded by `done` requires `applied` refuses to finish. The
# commit in the record is the one the push left (`git rev-parse HEAD` in the worktree), and
# the event carries the repository `a` coordinate because that is what a repository feed
# filters on — see `hng ngit applied`.
#
# Why it cannot move the clone: the daemon serves this checkout, so a script that leaves it
# on a proposal branch makes that proposal live. Everything below runs in a throwaway
# worktree, the clone's HEAD is snapshotted before the first git command and verified on
# exit (exit 5 if it moved), and scripts/live_checkout_guard.sh is the helper for any script
# that thinks it needs a branch.
set -uo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
VENV=${VENV:-$REPO/.venv}
PYTHON=${PYTHON:-$VENV/bin/python}
GUARD="$REPO/scripts/live_checkout_guard.sh"
export PATH="${PATH:-/usr/local/bin:/usr/bin:/bin}"

pr=""; check=0; want_tip=""
while [ $# -gt 0 ]; do
  case "$1" in
    --check|--dry) check=1 ;;
    --tip) shift; want_tip="${1:-}"
           [ -n "$want_tip" ] || { echo "usage: --tip needs a revision"; exit 3; } ;;
    --tip=*) want_tip="${1#--tip=}" ;;
    -h|--help) awk 'NR > 1 && /^set -u/ {exit} NR > 1 {print}' "$0"; exit 0 ;;
    *) pr="$1" ;;
  esac
  shift
done
[ -n "$pr" ] || { echo "usage: scripts/merge_pr.sh <pr-id|nevent> [--check] [--tip <sha>]"; exit 3; }

# A card workspace may not merge. This is the same guard that refuses a worker's push to
# master (scripts/worker_push_guard.sh), checked here so the documented route is not a way
# around it — and so it fails before the fetch rather than after the gate.
"$REPO/scripts/worker_push_guard.sh" operator-only || exit 4

cd "$REPO" || exit 3
git fetch -q origin 2>/dev/null || { echo "FAIL fetch"; exit 3; }

# Snapshot the clone's HEAD, then verify on every exit path — including the failures — that
# this script never switched it. The work happens in a worktree; the daemon reads this tree.
before=$("$GUARD" snapshot 2>/dev/null) || before=""
wt=""
series=""
mailbox=""
cleanup() {
  if [ -n "$wt" ]; then
    git -C "$REPO" worktree remove --force "$wt" >/dev/null 2>&1
  fi
  # The retry's patch series is scratch, not output: remove it on every exit path.
  for file in "$series" "$mailbox"; do
    [ -n "$file" ] && rm -f "$file"
  done
  return 0
}
finish() {
  local code=$?
  cleanup
  if [ -n "$before" ] && ! "$GUARD" unchanged "$before" >/dev/null 2>&1; then
    printf 'FAIL the live checkout moved: was %s, now %s\n' "$before" \
      "$("$GUARD" snapshot 2>/dev/null)" >&2
    printf '     a script that needs a branch takes a worktree, never this clone:\n' >&2
    printf '     %s worktree <path> [ref]\n' "$GUARD" >&2
    code=5
  fi
  exit "$code"
}
trap finish EXIT

# A clone parked on a proposal branch still lets this merge land on origin/master, and that is
# the state the daemon must not stay in: say so once, without refusing a legitimate merge.
if ! "$GUARD" check >/dev/null 2>&1; then
  printf 'note: %s\n' "$("$GUARD" status 2>/dev/null)"
  printf '      this clone is not serving origin/master; return it afterwards:\n'
  printf '      git checkout master && git pull\n'
fi

status=$(timeout 60 ngit pr view "$pr" 2>/dev/null | awk '/^Status:/ {print $2}')
case "$status" in
  applied) echo "OK   already applied: $pr"; exit 0 ;;
  open|"") : ;;
  *) echo "FAIL $pr is ${status:-unknown}, not open"; exit 3 ;;
esac

# The verdict: a merge needs an approval that permits *this* revision. Three questions and
# one answer, every one of them read from the PR's own record rather than from the bridge's
# cache: who signed it (`ngit.reviewers`, the repository's maintainers and the review role --
# the same list the label pass resolves), what it says (an approval, not a changes request),
# and which revision it covers. A verdict is a kind-1111 comment or a kind-1985 `approved`
# label. A `Verdict:` comment names its tip in a `Tip:` line; a bare comment saying to merge
# ("Rebase and merge") and a label both cover the revision they are on -- they name a tip in
# a `Tip:` line or are at least as new as the event that named the head; one older than the
# head is refused as stale. The newest of the three wins, so a later changes request overrules
# an earlier approval whichever artefact carries it.
#
# The head comes from the PR's own events, not from `git ls-remote`: this repository's
# remote is an ngit remote and advertises no `pr/*` refs, and the commit `ngit pr apply`
# lands is the one the PR event carries anyway. The guard reads the newest kind-1619
# revision's `c` tag, or the kind-1618 root's when there is no revision. `--tip` is the
# deliberate override: name a revision and the approval must cover exactly that one.
# `--repo` is where the announcement's maintainers and relay hints are read from: this
# clone, which is the announced checkout.
tip_args=()
[ -n "$want_tip" ] && tip_args=(--tip "$want_tip")
verdict_check=$(PYTHONPATH="${PYTHONPATH:-$REPO/src}" "$PYTHON" \
  -m hermes_nostr_gateway.ngit_verdict "$pr" "${tip_args[@]}" --repo "$REPO" 2>&1)
case $? in
  0) ;;
  9) echo "$verdict_check"; exit 9 ;;
  # Anything else is the check failing to run, not a verdict: a missing interpreter, an
  # import error, or no tip anywhere to compare against must not read as "ask a reviewer".
  *) echo "$verdict_check"; exit 3 ;;
esac

wt=$(mktemp -d "${TMPDIR:-/tmp}/merge-pr.XXXXXX")
git worktree add --detach -q "$wt" origin/master || { echo "FAIL worktree"; exit 3; }

# `ngit pr apply` replays the proposal's patches with `git am`, which applies textually: a
# hunk whose context has moved is refused even when the change is additive and the merge
# would be trivial. Two cards that both append a section to `docs/decisions.md` are exactly
# that case, and they are most of what a batch of approved PRs hits. So a failed apply is
# retried once the way a rebase would: the same patch series, applied with a three-way merge
# (`git am -3`), which reconstructs the base tree and consults `.gitattributes`
# (`docs/decisions.md` is `merge=union`). A fresh worktree is used because the failed apply
# leaves its own part-way through an `am`. The union names only the decision log: two verbs
# added to the same dispatch chain still conflict under the retry, so that class needs a
# rebase and a person. Exit 1 still means a real conflict: the three-way merge could not
# settle it either.
if ! (cd "$wt" && timeout 180 ngit pr apply "$pr" >/dev/null 2>&1); then
  git -C "$REPO" worktree remove --force "$wt" >/dev/null 2>&1 || true
  wt=$(mktemp -d "${TMPDIR:-/tmp}/merge-pr.XXXXXX")
  git worktree add --detach -q "$wt" origin/master || { echo "FAIL worktree"; exit 3; }
  echo "RETRY $pr: the patch series needed a three-way merge"
  series=$(mktemp "${TMPDIR:-/tmp}/merge-pr-patches.XXXXXX")
  mailbox="$series.mbox"
  if ! (cd "$wt" && timeout 180 ngit pr apply --stdout "$pr" > "$series" 2>/dev/null); then
    echo "CONFLICT $pr against origin/master"
    echo "     ngit could not print the patch series to retry it"
    exit 1
  fi
  # ngit's own notices can precede the patches on stdout (its `--json` output has the same
  # habit); `git am` wants a mailbox and nothing else, so start at the first `From ` line.
  awk 'seen || /^From [0-9a-f][0-9a-f]* Mon Sep 17/ {seen = 1; print}' "$series" > "$mailbox"
  if ! grep -q '^From [0-9a-f]' "$mailbox"; then
    echo "CONFLICT $pr against origin/master"
    echo "     the patch series is not a mailbox git am can read"
    exit 1
  fi
  if ! (cd "$wt" && timeout 180 git am -3 "$mailbox" >/dev/null 2>&1); then
    echo "CONFLICT $pr against origin/master"
    git -C "$wt" diff --name-only --diff-filter=U | head -5
    git -C "$wt" am --abort >/dev/null 2>&1 || true
    exit 1
  fi
fi

# Authorship, on the commits this PR adds. Every one of them has to say which card wrote it,
# because the trailer is the only place `git log` can answer that without the board. It is
# checked here and never written here: a merge-time attribution would be a guess for a PR whose
# commits never said, and rewriting them would change the history the review covered. The
# trailer itself is the worker's, written by the commit-msg hook in scripts/card_trailer.sh.
commits=$(git -C "$wt" rev-list origin/master..HEAD)
if [ -z "$commits" ]; then
  echo "FAIL $pr applies no commits onto origin/master"
  echo "     it is already in master (a rebased proposal): close it with a kind-1632 status event"
  # A re-push can publish a second proposal for the same branch while this one is being
  # merged; the close then has to name the one that survived. Ask the checkout what else is
  # open on this branch and print the exact command, so the reason is never empty.
  successor=$(PYTHONPATH="${PYTHONPATH:-$REPO/src}" "$PYTHON" -m hermes_nostr_gateway.ngit_close \
    successors "$pr" --repo "$REPO" 2>/dev/null) || successor=""
  if [ -n "$successor" ]; then
    printf '%s\n' "$successor" | sed 's/^/     /'
  else
    echo "     no other open proposal shares this branch; name the successor in the reason anyway:"
    echo "     ngit pr close $pr --reason 'Superseded by <id> (tip <sha>): <why>'"
  fi
  exit 3
fi
missing=()
unnamed=()
cards=" "
for sha in $commits; do
  values=$(git -C "$wt" show -s --format='%(trailers:key=Card,valueonly)' "$sha" \
    | sed '/^[[:space:]]*$/d')
  if [ -z "$values" ]; then
    missing+=("$(git -C "$wt" show -s --format='%h %s' "$sha")")
    continue
  fi
  while IFS= read -r value; do
    [ -n "$value" ] || continue
    case "$value" in
      operator|t_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]) ;;
      *) unnamed+=("'$value' (on $(git -C "$wt" show -s --format='%h' "$sha"))"); continue ;;
    esac
    case "$cards" in
      *" $value "*) ;;
      *) cards="$cards$value " ;;
    esac
  done <<< "$values"
done

if [ ${#unnamed[@]} -gt 0 ]; then
  printf 'REFUSED: a Card trailer names something that is not a card.\n' >&2
  for item in "${unnamed[@]}"; do printf '  %s\n' "$item" >&2; done
  printf '  A trailer is `Card: t_xxxxxxxx` (a board card) or `Card: operator`.\n' >&2
  printf '  Rule: docs/working-on-this-repo.md, "Every commit says which card wrote it".\n' >&2
  exit 6
fi

if [ ${#missing[@]} -gt 0 ]; then
  printf 'REFUSED: these commits carry no `Card:` trailer, so nothing says which wrote them:\n' >&2
  for item in "${missing[@]}"; do printf '  %s\n' "$item" >&2; done
  printf '\n  Install the hook once per clone, then push the branch again:\n\n' >&2
  printf '      scripts/card_trailer.sh install\n' >&2
  printf '      git push origin HEAD:refs/heads/pr/<slug>\n\n' >&2
  printf '  Or write the trailer yourself -- git commit --amend --trailer "Card: operator"\n' >&2
  printf '  fixes the tip; a whole branch takes a rebase with the same --trailer.\n' >&2
  printf '  Rule: docs/working-on-this-repo.md, "Every commit says which card wrote it".\n' >&2
  exit 6
fi

# And the board's half: the card has to be in `review` or `done`. The helper reads the bridge's
# `ngit_links` row for the PR root (the PR's own card) and every card a trailer names, so an
# operator's `Card: operator` does not release a worker's running card. Exit 7 is the refusal;
# 3 means the box cannot answer (no config, no board), which is this script's own state error.
set -- "$pr" --repo "$REPO"
for value in $cards; do
  [ "$value" = operator ] && continue
  set -- "$@" --card "$value"
done
answer=$(PYTHONPATH="${PYTHONPATH:-$REPO/src}" "$PYTHON" -m hermes_nostr_gateway.ngit_merge \
  "$@" 2>&1)
code=$?
case "$code" in
  0) ;;
  7) printf '%s\n' "$answer" >&2; exit 7 ;;
  *) printf '%s\n' "${answer:-FAIL the card check did not run (exit $code)}"; exit 3 ;;
esac

(cd "$wt" && "$VENV/bin/ruff" check src tests scripts benchmarks >/dev/null 2>&1) \
  || { echo "FAIL ruff"; exit 2; }
tests=$(cd "$wt" && PYTHONPATH="$wt/src" "$VENV/bin/python" -m pytest -q 2>&1 | tail -1)
case "$tests" in
  *" failed"*|*" error"*) echo "FAIL $tests"; exit 2 ;;
esac

if [ "$check" = 1 ]; then
  echo "OK   would apply $pr | $tests"
  exit 0
fi

git -C "$wt" push -q origin HEAD:master || { echo "FAIL push"; exit 2; }
git -C "$REPO" fetch -q origin 2>/dev/null

# The push landed; the record is what makes the PR read `applied` and releases a card's
# guard. The commit is the worktree's HEAD — the one master now points at — and it has to
# be published from the live checkout, whose `ngit repo --json` names the address and the
# relays this repository's readers use. `HNG_CONFIG` and `HNG_NSEC_FILE` are for an operator
# whose config or signer is not this box's default; the record is signed by the key that
# publishes it, so a merge made with another maintainer key publishes with that key too.
commit=$(git -C "$wt" rev-parse HEAD)
hng=("$VENV/bin/hng")
[ -n "${HNG_CONFIG:-}" ] && hng+=(--config "$HNG_CONFIG")
nsec=()
[ -n "${HNG_NSEC_FILE:-}" ] && nsec+=(--nsec-file "$HNG_NSEC_FILE")
record_cmd=("${hng[@]}" ngit applied "$pr" --commit "$commit" --repo "$REPO" "${nsec[@]}")

if ! record=$("${record_cmd[@]}" 2>&1); then
  echo "FAIL applied $pr: content is in master ($commit), the applied record is not published"
  printf '%s\n' "$record" | sed 's/^/     /' | head -3
  echo "     until it is, the PR reads open and a guarded card refuses completion. Retry:"
  printf '     '; printf '%q ' "${record_cmd[@]}"; echo
  exit 8
fi
echo "OK   applied $pr | $tests | master $(git -C "$REPO" rev-parse --short origin/master)"
echo "     $record"

# The issue half. A card that began life as an issue has an `ngit_links` row naming that
# issue, and this merge is the issue's answer: publish one kind-1631 resolution per linked
# issue, through the same key and relay set as the applied record. A card with no issue link
# is a quiet no-op -- most cards have none -- and the command reads the issue's status first,
# so running it twice publishes once. The applied record above stays published whatever
# happens here; exit 10 says the merge landed and the issue still reads open.
resolved_cmd=("${hng[@]}" ngit resolved)
for value in $cards; do
  [ "$value" = operator ] && continue
  if ! resolved=$("${resolved_cmd[@]}" --card "$value" --pr "$pr" --commit "$commit" \
      --repo "$REPO" "${nsec[@]}" 2>&1); then
    echo "FAIL resolved $pr: content and the applied record are in; an issue's resolution is not"
    printf '%s\n' "$resolved" | sed 's/^/     /' | head -3
    echo "     card $value is linked to an issue that still reads unresolved (or carries no"
    echo "     comment saying how it landed). Retry:"
    printf '     '; printf '%q ' "${resolved_cmd[@]}" --card "$value" --pr "$pr" \
      --commit "$commit" --repo "$REPO" "${nsec[@]}"; echo
    exit 10
  fi
  [ -n "$resolved" ] && printf '%s\n' "$resolved"
done

