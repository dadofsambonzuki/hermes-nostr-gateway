#!/usr/bin/env bash
# open-pr v1 -- start a proposal, or push one, with the traps checked before the push.
#
#   scripts/open_pr.sh start <slug> --card t_xxxxxxxx | --operator [--from <ref>]
#   scripts/open_pr.sh push [<slug>] [--revision] [--check]
#
# `start` makes a worktree on a fresh `pr/<slug>` branch from `origin/master` and leaves the
# operator's clone where it was; `push` checks the branch, the tree and the trailers, pushes,
# reads the proposal back, and publishes the join on both threads (the issue each `Card:`
# trailer names gets a comment naming the proposal, and the proposal gets one naming the issue).
# Exit: 0 done (or, with --check, a proposal that would push),
# 1 nothing to propose, 2 not a proposal branch, 3 usage or not a checkout, 4 that proposal
# already exists on origin, 5 pushed but no proposal could be read back, 6 a commit carries
# no `Card:` trailer, 7 the checkout has uncommitted changes.
#
# Why a script: the open route is four commands with a trap in each. The clone the daemon
# serves must not be switched, so the branch lives in a worktree (scripts/live_checkout_guard.sh
# is the helper). The branch name is the proposal's identity, so it has to be unique per
# proposal -- the bridge folds a second push on the same branch onto the first root, and the
# second card's comments are then never read. Every commit has to say which card wrote it, or
# the merge route refuses the PR hours later (exit 6 of scripts/merge_pr.sh, the same rule and
# the same words here). And the push itself publishes the proposal: it is not a local commit.
#
# The checkout a `push` runs in may be a card worktree -- that is the normal case -- so
# nothing here refuses one; scripts/worker_push_guard.sh is what stops a card's push to master,
# and this script never asks for master.
set -uo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
# The venv lives in the clone, and a worktree has none of its own: ask git where the shared
# git directory is, because a card worktree is where `push` normally runs.
common=$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) \
  || common=""
main=${common%/.git}
if [ -n "$main" ] && [ -x "$main/.venv/bin/python" ]; then
  VENV=${VENV:-$main/.venv}
else
  VENV=${VENV:-$REPO/.venv}
fi
PYTHON=${PYTHON:-$VENV/bin/python}
HNG=${HNG:-$VENV/bin/hng}
GUARD="$REPO/scripts/live_checkout_guard.sh"
export PATH="${PATH:-/usr/local/bin:/usr/bin:/bin}"

#: Shell case cannot express a repetition, so an eight-hex tail is spelled out (card_trailer.sh).
TASK_CASE='t_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'

usage() {
  cat <<'EOF'
usage: scripts/open_pr.sh start <slug> --card t_xxxxxxxx | --operator [--from <ref>]
       scripts/open_pr.sh push [<slug>] [--revision] [--check]

  start    a worktree on a new pr/<slug> branch from origin/master (default --from), then
           print the commit and push commands. --card names the board card the commits are
           for and puts it in the path, so the commit-msg hook writes the trailer; --operator
           says the work is the operator's own, which the commit line then spells out.
  push     check the branch, the tree and the trailers, push to origin (which publishes the
           proposal) and read it back. --check stops before the push. --revision says a
           push to a branch that already exists is intended: it re-tips the proposal and
           the approval that covered the old tip is stale.

Exit: 0 done, 1 nothing to propose, 2 not a proposal branch, 3 usage or not a checkout,
      4 that proposal already exists on origin, 5 pushed but no proposal could be read back,
      6 a commit carries no `Card:` trailer, 7 the checkout has uncommitted changes.
EOF
}

refuse() {
  code=$1
  shift
  printf 'REFUSED: %s\n' "$1" >&2
  shift
  for line in "$@"; do printf '         %s\n' "$line" >&2; done
  exit "$code"
}

# A slug is the branch's whole identity after `pr/`: lowercase, digits and dashes.
check_slug() {
  case "$1" in
    ""|-*|*[!a-z0-9-]*) return 1 ;;
  esac
  return 0
}

is_card() {
  case "$1" in
    $TASK_CASE) return 0 ;;
  esac
  return 1
}

start() {
  slug=${1:-}
  card=${2:-}
  operator_card=${3:-0}
  from=${4:-origin/master}
  if ! check_slug "$slug"; then
    refuse 3 "a slug is lowercase letters, digits and dashes, and is the proposal's identity" \
      "got '$slug'; the branch is pr/<slug> and two proposals may not share one"
  fi
  if [ -n "$card" ] && [ "$operator_card" = 1 ]; then
    refuse 3 "pass one of --card or --operator, not both" \
      "an operator's commits say so: git commit --trailer 'Card: operator'"
  fi
  if [ -z "$card" ] && [ "$operator_card" = 0 ]; then
    refuse 3 "every commit says which card wrote it, so this needs one of --card or --operator" \
      "--card t_xxxxxxxx  a board card (the hook writes the trailer for you)" \
      "--operator          your own work (the commit line below spells the trailer out)"
  fi
  if [ -n "$card" ] && [ "$card" != operator ] && ! is_card "$card"; then
    refuse 3 "--card takes a board card id (t_ + 8 hex), not '$card'" \
      "the merge route refuses a trailer that names something that is not a card (exit 6)"
  fi
  if ! git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1; then
    refuse 3 "not a git checkout: $REPO"
  fi
  git -C "$REPO" fetch -q origin \
    || refuse 3 "git fetch origin failed" "the branch has to start from what origin has"

  branch="pr/$slug"
  if git -C "$REPO" show-ref --verify --quiet "refs/heads/$branch"; then
    refuse 4 "$branch already exists in this clone" \
      "a branch is the proposal's identity: pick another slug, or push an existing checkout with" \
      "  scripts/open_pr.sh push $slug --revision"
  fi
  remote_heads=$(git -C "$REPO" ls-remote --heads origin "refs/heads/$branch") \
    || refuse 3 "git ls-remote origin failed" "cannot tell whether $branch already exists"
  if [ -n "$remote_heads" ]; then
    refuse 4 "$branch already exists on origin" \
      "a re-push folds onto that proposal and the new comments are never read;" \
      "continue it deliberately with:  scripts/open_pr.sh push $slug --revision"
  fi

  if [ -n "$card" ] && [ "$card" != operator ]; then
    path="$REPO/.worktrees/$card-$slug"
  else
    path="$REPO/.worktrees/pr-$slug"
  fi
  if [ -e "$path" ]; then
    refuse 3 "$path already exists" \
      "prune a stale worktree (git -C $REPO worktree list; git worktree prune) and re-run"
  fi
  "$GUARD" worktree "$path" "$from" "$REPO" || exit 3
  git -C "$path" switch -q -c "$branch" \
    || refuse 3 "the worktree exists but $branch could not be created in it"

  printf 'proposal:  %s in %s, from %s\n' "$branch" "$path" "$from"
  printf 'clone:     still on %s -- the daemon serves that tree, so it never moves\n' \
    "$(git -C "$REPO" rev-parse --abbrev-ref HEAD)"
  if [ -n "$card" ] && [ "$card" != operator ]; then
    printf 'commit:    the commit-msg hook writes Card: %s from the path\n' "$card"
    printf '           (scripts/card_trailer.sh install, once per clone, if it is not there)\n'
  else
    printf "commit:    git commit --trailer 'Card: operator' -m '<subject>'\n"
    printf '           an operator commit says so; the hook leaves an existing trailer alone\n'
  fi
  printf 'then:      scripts/open_pr.sh push %s\n' "$slug"
}

push() {
  slug=${1:-}
  revision=${2:-0}
  check=${3:-0}
  top=$(git -C . rev-parse --show-toplevel 2>/dev/null) \
    || refuse 3 "not inside a git checkout"
  branch=$(git -C "$top" rev-parse --abbrev-ref HEAD 2>/dev/null) || branch=""
  [ -n "$branch" ] || refuse 3 "cannot read HEAD in $top"
  case "$branch" in
    master|main)
      refuse 2 "this checkout is on $branch" \
        "the open route publishes a proposal branch, never the base branch:" \
        "  scripts/open_pr.sh start <slug> --card t_xxxxxxxx | --operator"
      ;;
    pr/*) ;;
    *)
      refuse 2 "this checkout is on $branch, which is not a proposal branch" \
        "a proposal is a branch named pr/<slug>; a bare HEAD is not one, and a branch name is" \
        "the proposal's identity (two proposals on one name are folded into one)"
      ;;
  esac
  if [ -n "$slug" ]; then
    check_slug "$slug" || refuse 3 "a slug is lowercase letters, digits and dashes: got '$slug'"
    [ "$branch" = "pr/$slug" ] \
      || refuse 2 "this checkout is on $branch, not pr/$slug" \
        "a proposal is pushed from the branch it is, not from a renamed HEAD"
  fi

  dirty=$(git -C "$top" status --porcelain --untracked-files=no)
  if [ -n "$dirty" ]; then
    printf 'REFUSED: the checkout has uncommitted changes, so the proposal is not what is here.\n' >&2
    printf '%s\n' "$dirty" | sed 's/^/         /' >&2
    exit 7
  fi
  untracked=$(git -C "$top" status --porcelain --untracked-files=all | sed -n 's/^?? //p')
  if [ -n "$untracked" ]; then
    printf 'note: %s untracked file(s) are not in the proposal:\n' \
      "$(printf '%s\n' "$untracked" | wc -l | tr -d ' ')" >&2
    printf '%s\n' "$untracked" | sed 's/^/         /' >&2
  fi

  git -C "$REPO" fetch -q origin \
    || refuse 3 "git fetch origin failed" "the commits are measured against origin/master"
  commits=$(git -C "$top" rev-list origin/master..HEAD)
  if [ -z "$commits" ]; then
    refuse 1 "$branch carries no commit origin/master does not have" \
      "commit first; a push with nothing new answers 'no commits after latest tip of inferred PR'"
  fi

  # The same rule and the same words as scripts/merge_pr.sh (exit 6): a trailer is the only
  # place git log can say which card wrote a commit without the board.
  missing=()
  unnamed=()
  for sha in $commits; do
    values=$(git -C "$top" show -s --format='%(trailers:key=Card,valueonly)' "$sha" \
      | sed '/^[[:space:]]*$/d')
    if [ -z "$values" ]; then
      missing+=("$(git -C "$top" show -s --format='%h %s' "$sha")")
      continue
    fi
    while IFS= read -r value; do
      [ -n "$value" ] || continue
      case "$value" in
        operator) ;;
        $TASK_CASE) ;;
        *) unnamed+=("'$value' (on $(git -C "$top" show -s --format='%h' "$sha")") ;;
      esac
    done <<< "$values"
  done
  if [ ${#unnamed[@]} -gt 0 ]; then
    printf 'REFUSED: a Card trailer names something that is not a card.\n' >&2
    for item in "${unnamed[@]}"; do printf '         %s\n' "$item" >&2; done
    printf '         A trailer is `Card: t_xxxxxxxx` (a board card) or `Card: operator`.\n' >&2
    exit 6
  fi
  if [ ${#missing[@]} -gt 0 ]; then
    printf 'REFUSED: these commits carry no `Card:` trailer, so nothing says which wrote them:\n' >&2
    for item in "${missing[@]}"; do printf '         %s\n' "$item" >&2; done
    printf '         Use git commit --amend --trailer "Card: operator" for the tip;\n' >&2
    printf '         a whole branch takes a rebase with the same --trailer.\n' >&2
    printf '         A merge refuses this later (scripts/merge_pr.sh, exit 6) -- fix it now.\n' >&2
    exit 6
  fi

  exists=0
  remote_heads=$(git -C "$REPO" ls-remote --heads origin "refs/heads/$branch") \
    || refuse 3 "git ls-remote origin failed" "cannot tell whether $branch is already a proposal"
  if [ -n "$remote_heads" ]; then exists=1; fi
  if [ "$exists" = 1 ] && [ "$revision" = 0 ]; then
    refuse 4 "$branch already exists on origin, so this push would not open a proposal" \
      "it would re-tip the existing one, and the approval that covered the old tip is stale;" \
      "if that is what you mean, say so:  scripts/open_pr.sh push --revision" \
      "a rebase is a revision too: publish the full patch set with ngit pr send --in-reply-to"
  fi

  count=$(printf '%s\n' "$commits" | wc -l | tr -d ' ')
  if [ "$check" = 1 ]; then
    printf 'would push: %s (%s commit(s) onto origin/master)\n' "$branch" "$count"
    [ "$exists" = 1 ] && printf 'revision:   the proposal exists; this re-tips it and needs a fresh verdict\n'
    return 0
  fi
  [ "$exists" = 1 ] && printf 'revision:   re-tipping %s; the verdict on the old tip is stale\n' "$branch"

  git -C "$top" push -u origin "HEAD:refs/heads/$branch" \
    || refuse 3 "git push origin $branch failed" "nothing was published; the output above says why"
  short=$(git -C "$top" rev-parse --short HEAD)

  # Read the proposal back: a push that reported success is a receipt, and the id is what the
  # reviewer and the merge route need. Without ngit or the venv the lookup cannot run, and
  # that is reported rather than turned into a failure of a push that did land.
  if command -v ngit >/dev/null 2>&1 && [ -x "$PYTHON" ]; then
    listing=$(cd "$top" && ngit pr list --status open --json 2>/dev/null) || listing=""
    pr_id=""
    if [ -n "$listing" ]; then
      pr_id=$(printf '%s' "$listing" | "$PYTHON" -c '
import json, sys
branch = sys.argv[1]
rows = json.load(sys.stdin)
for row in rows:
    if str(row.get("branch") or "").split("(")[0] == branch:
        print(str(row.get("id") or ""))
        break
' "$branch" 2>/dev/null) || pr_id=""
    fi
    if [ -z "$pr_id" ]; then
      printf 'pushed:    %s (%s)\n' "$branch" "$short"
      printf 'REFUSED:   the push landed but no open proposal on this branch could be read back.\n' >&2
      printf '           a push is not a proposal until the event is on a relay: check by hand\n' >&2
      printf '           (ngit pr list --status open) before telling a reviewer to look.\n' >&2
      exit 5
    fi
    printf 'proposal:  %s\n' "$pr_id"
    printf 'branch:    %s (%s, %s commit(s))\n' "$branch" "$short" "$count"
    printf 'read back: open on the relays; view it with  ngit pr view %s\n' "$pr_id"

    # The join, on both threads: the issue each trailer card came from gets a comment naming the
    # proposal, and the proposal gets one naming the issue. Best effort and never fatal -- the
    # proposal is published, and re-pushing to repair a comment would publish a revision and
    # stale the verdict. `hng ngit link` is the retry, and it reads both threads first, so it
    # publishes only the half that is missing.
    link_cards=$(git -C "$top" log --format='%(trailers:key=Card,valueonly)' origin/master..HEAD \
      | sed '/^[[:space:]]*$/d' | grep -v '^operator$' | sort -u)
    if [ -n "$link_cards" ] && [ -x "$HNG" ]; then
      link_args=()
      for value in $link_cards; do link_args+=(--card "$value"); done
      if linked=$(HNG_CONFIG="${HNG_CONFIG:-$REPO/config.yaml}" "$HNG" ngit link --pr "$pr_id" \
          --repo "$REPO" "${link_args[@]}" 2>&1); then
        [ -n "$linked" ] && printf '%s\n' "$linked" | sed 's/^/           /'
      else
        printf 'note:      the proposal is published; the issue link did not:\n' >&2
        printf '%s\n' "$linked" | sed 's/^/           /' >&2
        printf '           retry: hng ngit link --pr %s %s\n' "$pr_id" "${link_args[*]}" >&2
      fi
    fi
    return 0
  fi
  printf 'pushed:    %s (%s, %s commit(s))\n' "$branch" "$short" "$count"
  printf 'read back: skipped (ngit or the venv is not available); ngit pr list --status open shows it\n'
}

cmd=${1:-}
[ $# -gt 0 ] && shift
case "$cmd" in
  start)
    slug=""; card=""; operator_card=0; from="origin/master"
    while [ $# -gt 0 ]; do
      case "$1" in
        --card) card=${2:-}; shift 2 ;;
        --operator) operator_card=1; shift ;;
        --from) from=${2:-}; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *)
          if [ -z "$slug" ]; then slug=$1; shift
          else printf 'unknown argument: %s\n' "$1" >&2; exit 3
          fi
          ;;
      esac
    done
    start "$slug" "$card" "$operator_card" "$from"
    ;;
  push)
    slug=""; revision=0; check=0
    while [ $# -gt 0 ]; do
      case "$1" in
        --revision) revision=1; shift ;;
        --check|--dry) check=1; shift ;;
        -h|--help) usage; exit 0 ;;
        -*) printf 'unknown argument: %s\n' "$1" >&2; exit 3 ;;
        *)
          if [ -z "$slug" ]; then slug=$1; shift
          else printf 'unknown argument: %s\n' "$1" >&2; exit 3
          fi
          ;;
      esac
    done
    [ "$slug" = "-" ] && slug=""
    push "$slug" "$revision" "$check"
    ;;
  -h|--help) usage ;;
  "")
    printf 'open_pr.sh: expected a command\n' >&2
    usage >&2
    exit 3
    ;;
  *) printf 'unknown command: %s\n' "$cmd" >&2; usage >&2; exit 3 ;;
esac
