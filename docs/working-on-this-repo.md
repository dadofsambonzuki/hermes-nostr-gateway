# Working on this repository

Notes for whoever is driving the checkout — an agent or a person. The gateway's own behaviour is
in the [README](../README.md); this is about changing it without burning a context window.

## Opening a PR

```sh
scripts/open_pr.sh start <slug> --card t_xxxxxxxx | --operator
scripts/open_pr.sh push [<slug>] [--revision] [--check]
```

`start` adds a worktree under `.worktrees/` on a new `pr/<slug>` branch from `origin/master` —
never by switching the clone, which the daemon serves — and prints the commit line and the push.
`push` checks what the merge route will check: a `pr/` branch that is not `master`, a clean tree,
and a `Card:` trailer on every commit (`git commit --trailer 'Card: operator'`, or the id the hook
writes from a card worktree's path), then pushes — the push *is* the publish — and reads the
proposal back with `ngit pr list`. `--check` stops before the push.

Its refusals are the merge route's words, early enough to fix them: exit 1 nothing to propose,
2 not a proposal branch, 4 the proposal already exists (a second push re-tips it, so it needs
`--revision` and a fresh verdict), 5 pushed but no proposal read back, 6 a commit carries no
`Card:` trailer, 7 uncommitted changes. A branch name is a proposal's identity, so a slug is
unique per proposal: two pushes on one name are folded onto the first root by the bridge.

## Merging a PR

```sh
scripts/merge_pr.sh <pr-id|nevent>            # apply onto master, gate, push
scripts/merge_pr.sh <pr-id|nevent> --check    # apply and gate only
```

Exit codes: 0 applied (or would), 1 a conflict the three-way retry could not settle, 2 gate failure
or a refused push, 3 usage or state error, 4 a card workspace (not the operator's), 5 the live
checkout moved mid-run, 6 a commit carries no card trailer (none at all, or one that names something
that is not a card), 7 the card is not in `review` or `done`, 8 merged but the applied record
(kind-1631) did not publish, 9 no approved verdict from a permitted reviewer covering this tip, 10
merged and applied but the resolved record (kind-1631) for an issue the card came from did not
publish. One code, one meaning: 5 says the checkout moved and the operator backs it out, 8 says the
content is in `master` and the record is missing, 10 says the PR is recorded and the issue it
answered still reads open, and 6, 7 and 9 are the authorship route refusing — each names the part it
refused: [the commit trailer](#every-commit-says-which-card-wrote-it),
[the card](#a-merge-needs-the-card-in-review-or-done),
[the signature](#a-merge-needs-a-second-signature-covering-the-tip-it-lands).

**A moved hunk is not a conflict.** `ngit pr apply` replays the proposal's patches textually, so two
PRs that both append to `docs/decisions.md` refuse the second one even though the merge is trivial.
The script retries once with `git am -3`, in a fresh worktree, and `docs/decisions.md` is
`merge=union` in `.gitattributes`, so both appends land. The union names that one file: two verbs
added to the same dispatch chain still conflict under the retry, so that class needs a rebase and a
person. Only what the three-way merge cannot settle exits 1. Do not resolve one of those by hand in
the worktree the script made: it is removed on exit. Rebase the branch, push the revision, and
re-review the new tip.

**A batch is merged in dependency order, leaf first.** Merge the PRs nothing else in the batch
depends on first, and the rest after them; for the decision-log append class the retry makes the
remainder one pass, because each one is a three-way merge against what has already landed rather
than a person reading a conflict marker. Anything the retry cannot settle — a verb added to the
same table, a real overlap — still exits 1. What genuinely depends on an unmerged PR goes last, or
is cut from that PR's branch and says so with `-o base=` (see the skill's "Several PRs from one
base"). The batch needs no special mode — the loop is the route:

```sh
for pr in <leaf-first ids>; do scripts/merge_pr.sh "$pr" || echo "needs a person: $pr"; done
```


**A merge is for the tip a reviewer approved.** The guard reads the tip from the verdict comment
itself — the `Tip: <sha>` line the pass publishes with it — and refuses when it differs from the
branch's current tip, which `merge_pr.sh` reads from origin, so a push after the approval is
caught before the next bridge pass. An approval that names no tip, or one that names an earlier
one, is refused. Re-review the new tip; do not merge it on the old word. A maintainer's plain
comment saying to merge (`Rebase and merge`, `LGTM`) is an approval on its own: it names a tip
in a `Tip:` line or covers the head when it is at least as new as the event that named that
head, and one older than the head is refused as stale.

**PRs are not branches here.** The remote is an ngit remote: a fetch prunes `pr/*` refs back to
`master`, so `git merge origin/pr/<something>` answers *"not something we can merge"* however
cleanly the PR would apply. The patches ride on the PR event itself, so `ngit pr apply` is the
route. It is also why a merged PR keeps reading `open`: `ngit pr apply` replays the patch series
as **new** commits, so the tip the PR event names never becomes an ancestor of `master`. The
bridge settles that itself — it compares patch ids against the branch (`applied.py`) and finishes
the card, saying so — so nothing has to be closed to record a landing. A proposal that will not
land is closed with a maintainer kind-1632 status event, not a kind-5 deletion (the relay refuses
a deletion of someone else's event).
A proposal that will not land — a duplicate, or a rebase that applies no commits — is closed the same way,
and that close must name the successor:


**A revision is published with the full patch set, not a delta.**
`ngit pr send origin/master..HEAD --base $(git rev-parse origin/master) --in-reply-to <root id>`
updates an open PR; `--in-reply-to` with a range starting at the previous tip publishes only the
new commits, and `ngit pr apply` then fails on them because their parent is not in `master`.
Verified on ngit 3.0.5 here: the delta update is not appliable, the full-set update is.

The script exists because the hand-rolled loop — status lookup, worktree, merge, ruff, pytest,
push — is a dozen tool round-trips, and each one re-sends the caller's entire context.

**A merge ends with a kind-1631, not just a push.** `ngit pr apply` replays the proposal's
patches as *new* commits, so the proposal's commits never become ancestors of `master` and ngit
never infers `applied`: the content is in and the PR still reads `open`. So the script publishes
a maintainer status after the push naming the commit master now points at. The same record by
hand:

```sh
hng ngit applied <id|nevent> --commit <full 40-char sha> [--dry-run]
```

`--dry-run` prints the exact event instead of publishing it. The record is what releases a board
card's guard (`done` requires `applied`), so a merge without one leaves the card refusing
completion with its content already merged — exit 8 from the script says precisely that, and
prints the retry. The commit must be the full 40 characters: a short id names nothing a reader
can resolve, and the failure looks like a PR that never applied.

**The issue a card came from is resolved by the same merge, not by a keyword.** A card that
began life as an issue holds the store's `ngit_links` row for it, and the merge route publishes a
kind-1631 *resolved* record for every non-`operator` trailer card the PR names: `e` = the issue
root, `a` = the repository, `p` = the issue's author and the owner, `merge-commit-id`/`merge-commit`
= the commit master now points at. A card with no issue link is a quiet no-op. A commit keyword
(`Closes #deadbeef`) is not the mechanism and cannot be: `ngit pr apply` replays the patches as
new commits, so a line in the PR description never reaches the branch, and a worker who forgets
leaves the issue open silently. The keyword path stays a fallback the *reader* understands.

The same record by hand, from the store's link or by issue id:

```sh
hng ngit resolved --card <t_xxx> --pr <pr-id> --commit <full 40-char sha> [--dry-run]
hng ngit resolved <issue-id|nevent> --commit <full 40-char sha> [--dry-run]
```

It reads the issue's own status first: one already resolved (by a maintainer) prints the existing
event id and publishes nothing, so a retry is safe and two runs publish once. The bridge reads the
record back, moves the link to `resolved`, posts one channel line, and completes the card if it is
still open. A merge with no resolution is a record to republish by hand — `hng ngit resolved
--card <t_xxx> …` — not a completion the board refuses: the merge gate's `review`/`done` rule is
already the "work is done" signal.

The same command writes the comment beside the record: the issue gets one naming the proposal and
the commit `master` now points at (`Resolved: <commit>`), so a person reading the thread sees how
it landed, not only a client folding a status. It is idempotent on its own marker, which is what
makes a merge that published the record and not the comment heal on the retry above.

**The proposal and the issue reference each other while the work is open.** `scripts/open_pr.sh
push` publishes both comments once it has read the proposal back, and the same two by hand:

```sh
hng ngit link --pr <id|nevent> --card <t_xxx> [--card …] [--dry-run]
```

The issue comes from the store's link for each `Card:` trailer card; a card with no issue link is a
quiet no-op. Both threads are read first — a half already stated prints the event that says so and
publishes nothing — so a retry fills in only what is missing. A push that landed and failed here is
not a failed proposal: the script says so and prints this command, because re-pushing would publish
a revision and stale the verdict.

**Closing a proposal** is `hng ngit closed <id|nevent> --reason "<why>"`, not `ngit pr close`.
`ngit pr close` writes a 1632 with `e`/`alt`/`p` and no `a` tag; a repository's feed is filtered
by that coordinate, so the bridge and every other repository reader never see the close. A close
is for a proposal that will not land — a duplicate, or a rebase that applies no commits — and its
reason names the successor it left behind. Merged work is not closed: the proposal whose own
content landed takes the applied record above, naming the commit.

## Every commit says which card wrote it

A worker's commit carries a trailer naming the card it was done under; the operator's says
`Card: operator`, which is how operator work says so instead of saying nothing:

```text
Add the frame replay guard

Card: t_0123abcd
```

`git log` then answers "which card wrote this line" without the board, and because an ngit PR's
description is built from its commits' messages, the PR names it too.

The trailer is written by a `commit-msg` hook, installed once per clone exactly like the push
guard:

```sh
scripts/card_trailer.sh install     # once per clone
scripts/card_trailer.sh status      # installed? and what would this shell write?
```

Hooks live in the clone's shared git directory, so one install covers every worktree — and
therefore every card the dispatcher creates afterwards. The hook takes the id from the
dispatcher's marker (`HERMES_KANBAN_TASK`, or the `t_xxxxxxxx` at the front of a
`.worktrees/` path) and writes `Card: operator` from a shell that is nobody's card. A message
that already has a `Card:` trailer is left exactly as it is, so an operator working for a card
writes the id themselves and the hook never overwrites it.

`scripts/merge_pr.sh` refuses a PR (exit 6) when any commit it adds carries no trailer, or a
`Card:` value that is neither `t_xxxxxxxx` nor `operator`, and names the commits: a PR with no
card is either operator work, which should say so, or a worker going around the board. It is
checked there and never written there — an attribution the commits did not make is a guess, and
rewriting them would change the history the review covered. As with the push guard, `--no-verify`
or deleting the hook makes an untrailered commit a deliberate act rather than an accident, and the
merge route then refuses it.

## A merge needs the card in review or done

The board is the intent record, so the merge route reads it before it gates anything. The PR's
own card comes from the bridge's `ngit_links` row for the PR root; every card a `Card:` trailer
names is read as well. The link table is described under "State and recovery" in
[`ngit-bridge.md`](ngit-bridge.md); the board is the one `concord.projects` maps the checkout to,
a mapping defined in the [README](../README.md). A card in `running`, `ready`, `todo`,
`scheduled`, `triage` or `archived` refuses the merge (exit 7) and names the card and the status
it has; the remedy is on the board, not in the patch: move the card to `review`, or let its work
finish.

`review` and `done` allow it, because both mean nobody is still working on it. So does `blocked`
for the PR's **own** card, and that exception is the review lane's shape: the brief tells a
reviewer to park a reviewed PR's card with `kanban_block` (a reviewer cannot complete it — the
guard refuses a completion the verdict has not earned), and the person such a card waits for is
the person who merges. The bridge reads the verdict and finishes or re-queues the card on its
next pass; until it does, a parked review card must not block the merge route. A blocked **work**
card named by a trailer is still refused: a block there says the work is not finished, and a
merge does not overrule it.

`Card: operator` names operator work, and is not a bypass — a PR the bridge has linked still has
to satisfy its linked card, so operator work cannot land a worker's PR early. When the bridge
has not linked the PR yet, the board comes from the checkout's `concord.projects` entry, so a
block of operator work under a card is still checked rather than skipped.

The same answer without applying anything:

```sh
hng ngit merge-check <pr-id|nevent> [--card t_xxxxxxxx]... [--repo <checkout>]
```

`--card` adds a card the way a `Card:` trailer would — repeat it per card — so a refusal can be
reproduced without applying anything. It exits 0 allowed, 7 refused, 3 when the box cannot answer
(no `store:`, no board for the checkout). `scripts/merge_pr.sh` calls the same module (`python -m
hermes_nostr_gateway.ngit_merge`). This module answers the **card** half only; whether a verdict
permits the merge is the next section's question, answered from the PR's own record.

## A merge needs a second signature, covering the tip it lands

Before it applies anything `scripts/merge_pr.sh` answers three questions about the PR's newest
verdict — a kind-1111 comment or a kind-1985 `approved` label — and refuses with exit 9 unless
all three hold:

- **who signed it.** The signer must be a key the verdict allowlist names — the repository's
  maintainers (the announcement's own list, read from the checkout the merge runs in, unioned
  with `ngit.maintainers`), `ngit.reviewers` for the reviewers who are not maintainers, and the
  review role's own key. One function (`cli.review_allowlist`) resolves it for both the label
  pass and this guard, so the pair cannot drift into two answers. A self-authored change lands
  only with a second party's signature; a stranger's signature is not a review role's. The
  refusal names the npub it saw. A label is read as an event, not a string, because the guard's
  question about it is its signer: `ngit pr view --json` renders only the word.
- **what it says.** An approval, not a changes request: a merge does not overrule a reviewer who
  asked for work. The newest statement wins, whichever artefact carries it.
- **which revision it covers.** A comment carries a `Tip: <sha>` line (see
  [ngit-bridge](ngit-bridge.md), "The verdict on the PR") and it has to match the branch head
  the merge would apply, read from the PR's own events. A label carries a `Tip:` too when the
  review bot published it; a label a person set by hand approves the revision it is on, so it
  covers the current head when it is at least as new as the event that named that head. An
  approval of an earlier revision is refused — ask for a re-review of the tip that is there now.

A check that cannot run — no config, no `ngit`, no branch head to compare against — is exit 3,
not 9, because "ask a reviewer" would send the operator to the wrong person. The verdict is the
comment the review card publishes on the PR; there is no second place to record one.

## The live checkout stays on master

The daemon runs from this checkout — `.venv/bin/hng serve`, an editable install, whatever branch
the clone was last left on. So a clone parked on a proposal branch is a box quietly serving code
nobody merged: `master` moves on, `health` stays green, because a PR branch that passes its own
gates is a working gateway. That happened here (hours on `pr/blackhole-unauthorised` at `762f859`
while `master` moved six merges ahead), so the rule is checked in three places:

- **`hng doctor`** has a `checkout` check: HEAD must be a commit that exists on `origin/master`.
  It is not "the tree is clean" — a proposal branch is clean. A detached HEAD or a proposal
  branch fails the check and prints `cd <repo> && git checkout master && git pull`. A checkout
  that is simply behind `master` passes and says how far, because stale merged code is still
  merged code. A build with no clone (a wheel, a container) has nothing to check and says so.
- **`hng status`** prints one line without a daemon, for the day nobody runs doctor:
  `checkout: master @ 8025ca9 (3 behind master)`. A card worktree prints its own proposal branch
  — that is the truth about the tree you are in, not a verdict about the daemon's.
- **A script that needs a branch takes a worktree.** `scripts/merge_pr.sh` does its whole merge in
  a throwaway worktree, snapshots the clone's HEAD before the first git command and exits 5 if it
  moved. `scripts/live_checkout_guard.sh` is the helper for anything else:

  ```sh
  scripts/live_checkout_guard.sh status [repo]            # branch @ sha (n behind master)
  scripts/live_checkout_guard.sh check [repo]             # exit 1 unless HEAD is master
  scripts/live_checkout_guard.sh snapshot [repo]          # a token naming HEAD
  scripts/live_checkout_guard.sh unchanged <token> [repo] # exit 1 when HEAD moved
  scripts/live_checkout_guard.sh worktree <path> [ref]    # try a ref without touching the clone
  ```

To try a proposal, use a worktree: `scripts/live_checkout_guard.sh worktree /tmp/try-pr
origin/master`, then apply the PR there. Never `git checkout` in the clone itself — the next
`systemctl restart` then runs the proposal.

## The plugin adapter is a copy

The checkout being on `master` is only half of a deployment. Hermes does not import
`integrations/hermes-plugin/adapter.py`; it loads a **copy** from its plugins directory —
`$HERMES_HOME/plugins/nostr/adapter.py`, or wherever `--live`, `NOSTR_PLUGIN_PATH` or `adapter.path`
points. So an adapter change is live only when that copy is refreshed *and* the gateway restarts:

```sh
.venv/bin/hng adapter status              # both hashes, both mtimes, the gateway's start time
.venv/bin/hng adapter install             # backs the copy up, writes this build's file
sudo systemctl restart hermes-gateway     # yours to run: the verb never restarts a unit
```

`hng doctor`'s `adapter` check fails when the two hashes differ, so a box whose copy was never
refreshed is red instead of quietly running the previous adapter. A passing check still warns when
`ActiveEnterTimestamp` predates the live copy: the files are right and the process is old, which
the next restart fixes.

## A card workspace cannot merge

A kanban worker runs as the same user as the operator, so it holds push rights to `master`.
"Never merge" in a card body is not a control: four PRs were merged by card workers one
evening while the operator believed merges were waiting on review. The clone now carries a
`pre-push` guard that refuses a push to `refs/heads/master` or `refs/heads/main` from a card
workspace, and says why:

```text
REFUSED: a card workspace cannot push refs/heads/master.
  the checkout is a card worktree: …/.worktrees/t_0123abcd
  A merge is the operator's. Push the branch and let a review land it:
      git push origin HEAD:refs/heads/pr/<slug>
```

Hooks live in the clone's shared git directory, so every worktree uses the one file: a card
the dispatcher creates after the install is guarded without running anything inside the card.

```sh
scripts/worker_push_guard.sh install     # once per clone
scripts/worker_push_guard.sh status      # installed? is this shell a card workspace?
```

The hook is a copy, so a clone that pulls a newer guard keeps the old one until `install` runs
again — `status` reports that as `STALE` rather than `current`.

A shell is a **card workspace** when the dispatcher marked it (`HERMES_KANBAN_TASK` or
`HERMES_KANBAN_WORKSPACE`), or when the checkout is under `.worktrees/`. Those two are also
where the guard ends: a worktree made by hand from an unmarked shell is an operator's, and
`git push --no-verify` or deleting `.git/hooks/pre-push` skips the hook. Each of those turns
an accidental merge into a deliberate one, which is all a hook can honestly promise — it is
not a security boundary. There is no identity-based backstop behind it: a GRASP authorises a
push against the repository's maintainer set, not against a ref, so any confirmed maintainer
can move `master` and the remote cannot be asked to accept it from one key only. The check
and the alternatives that were weighed are in `docs/decisions.md`.

`scripts/merge_pr.sh` refuses in a card workspace too (exit 4), so the documented merge route
is not a way around the guard.

## A merge publishes `applied`, not `closed`

`ngit pr apply` replays the patch series, so the merge lands as **new commits** and the
proposal's tip is never an ancestor of `master`. ngit therefore cannot infer that the PR
landed, and the merge route must say so explicitly:

- **kind 1631 (`applied`)** with the commit it landed — this is what "merged" means, and it
  is what a client renders as applied.
- **kind 1632 (`closed`)** is for a proposal withdrawn without a merge. Using it for a landing
  reads as a withdrawal to anyone who did not watch the merge happen.

Both `scripts/merge_pr.sh` and the operator helper publish 1631 on success. Backfilling a PR
that was closed-as-applied earlier is the same event with the earlier commit.

## Gates

`ruff check src tests scripts benchmarks` and `pytest -q`. Both must pass on the *merged tree*,
not on the PR branch: PRs that touch the same file (README, `gateway.py`, `cli.py`) merge clean
individually and can still disagree once combined.

## Cost discipline

Measured on this repository's own work: a long agent thread spent 133M input tokens on the main
conversation against 1.9M on every code review combined. The reviews were not the cost; the
context resend was.

- **One call per sub-procedure, output clipped at source** — `| tail -3`, or grep for the failure
  line, never the whole suite tail.
- **Use `scripts/merge_pr.sh`** rather than the manual loop.
- **Delegate sweeps** — merge queues, gate runs, PR archaeology — to a worker whose context is
  disposable; it returns a paragraph, the thread keeps the decisions.
- **Start a new session per workstream.** The kanban board is the handoff, so nothing is lost and
  the context baseline resets.
- **Reviews are cheap.** Keep them; a review that costs 2% of the bill is the best value here.
