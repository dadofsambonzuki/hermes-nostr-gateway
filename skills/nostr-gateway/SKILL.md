---
name: nostr-gateway
description: Use when driving this Nostr gateway: answering health questions, reading drops, routes and ngit bridge passes.
---

# Driving the Nostr gateway

`hng` is the interface: the daemon's socket and the CLI run the same core, so a question
answered here is the answer the daemon would give. `--config <path>` is a global flag, so it
goes before the verb (`hng --config <path> doctor`) when the file is not `config.yaml` or
`$HNG_CONFIG`. Start with `hng doctor --json`; it is the preflight for everything below and
every failing check names its own fix.

This file is installed, not read from the checkout, so the words here can be older than the
build you are driving. Ask `hng skill status` (`--json` for the facts; exit 1 when the copy
differs, is missing a file, or cannot be read) and `hng skill install` to write this build's.
An edited copy needs `--force`, and an install never deletes a file the build no longer ships.

## Two engines, two kinds of failure

The daemon (`hng serve`) decides **per message**: policy gives one event exactly one reach,
the row is stored once, and the adapter is handed one frame. The ngit bridge
(`hng ngit sync`) decides **per pass**: it reads the repository, reconciles the board and
the `ngit_*` state tables, queues channel notices and moves each repository's cursor.
Attribute a failure to the engine that owns it. A message that never arrived or was
refused is the daemon's — ask `health`, `drops`, `recent`; a refusal is final for that
event and is not retried, so the fix is configuration or the sender resending. Work that
never appeared on the board, or a PR notice that never reached the channel, is the
bridge's — ask `ngit sync --dry-run`; a pass re-reads the repository every time, so most
pass failures clear on the next pass, and only its `failed`/`errors` counts are real.
The daemon's watcher only wakes a pass early; it never decides anything.

## Ask a question before acting

| question | command | `--json` carries |
| --- | --- | --- |
| Is anything wrong right now? | `hng health --json` | `verdict`, `degraded`, `reasons`, per-plane `planes`, `counts`, `relays` (verdict per relay), `notes`. The command exits non-zero when degraded, so a cron can read the exit code alone. |
| Is the daemon up, and are relays hearing anything? | `hng status --json` | `identity`, `checkout` (`branch`, `commit`, `behind`, `ahead`, `ok`), `daemon` (bool), `event_times`, `pending`, `blocked`, `drops`, `wraps`, `menu` (the catalogue the Hermes plugin wrote, and whether its last write failed), `threads` (the `concord.threads` posture and every live thread session by id), `relays[].verdict`/`detail`, `ngit_watch`. |
| What did policy refuse, and why? | `hng drops --json` | `drops[]` (plane, sender, kind, rule, why, reason, received_at, age_s, expired), `total`, `live`, `expired`, `ttl_s`. Add `--plane`, `--reason`, `--since-hours`. |
| What actually arrived? | `hng recent [N]` | Text rows only (no `--json`): time, direction, sender, reach, first 90 characters. |
| Does each channel map to a real checkout, project and board? | `hng projects --check --json` | Per entry: the mapping fields plus `checks[]` of `{name, ok, detail}` for `channel`, `config`, `checkout`, `project`, `board`; exit 1 on any gap. A `channel` check appears only when the key is not a 64-hex channel id (or `concord:<community-id>:<channel-id>`): a name resolves inbound messages and then loses every notice at send time. Plain `hng projects --json` lists the map only. |
| Which channel ids may I key `concord.projects` by? | `hng concord channels --json` | `[{id, name, community}]` for every readable channel of every joined community; `--community <id>` narrows it. It performs the same Control-plane read a refresh does (the store's grants alone are not the channel list) and falls back to the grants, with a note on stderr, when a relay is silent. A held invite contributes nothing. |
| Which profile, model and key would a conversation's turn use? | `hng route <conversation> --json`, or `hng route --check` for the whole config | The winning rule, `profile`, `model`/`provider`, `env_file`, and `ok`/`error` (`route_*`, `profile_*`). Exit 1 on an unresolved route. |
| What would a bridge pass do, without writing anything? | `hng ngit sync --channel concord:<community-id>:<channel-id> --dry-run --json` | `channel`, `repo`, `repo_address`, `board`, `assignee`, `issues{seen,created,ready,held,existing,comments,deleted,deferred,waiting,would_create,would_wait,resolved,would_resolve,published,would_publish}`, `mentions{seen,created,existing,ignored,deferred,would_create,requested,would_request}`, `prs{seen,signalled,merged,closed,existing,pending,tasks,review_errors,deferred,would_post,revisions,reopened,healed,would_heal,approved,changes,applied,completed,unblocked,blocked,would_close,folded,stale_pending,stale_orphaned,stale_oldest_s}`, `previews{built,failed,deferred,removed,expired,would_build,would_remove,would_expire}`, `posted`, `failed`, `errors`, `notes`. `folded` counts re-pushes folded onto an earlier root (each leaves a `skipped: folded onto <root>` row); `stale_pending` counts links that were already `pending` when the pass began and still are, `stale_orphaned` those with no notice queued at all. |
| Which cards are parked on a verdict no pass will read again? | `hng ngit reconcile --channel concord:<community-id>:<channel-id> --dry-run --json` | `channel`, `repo`, `repo_address`, `board`, `dry_run`, `cards[]{card,pr,from,to,assignee,verdict,verdict_event,why}`, `errors`, `notes`. Drop `--dry-run` to apply them; a second run moves nothing. |
| Is every open PR root on a channel's relays accounted for? | `hng ngit audit --channel concord:<community-id>:<channel-id> [--json]`, or `--all` for every mapping | `channel`, `repo`, `repo_address`, `open`, `linked`, `folded`, `skipped`, `unlinked`, `prs[]{pr,subject,author,branch,created_at,verdict,state,task,why}`, `errors`, `notes`. Read-only; exit 1 when anything is `unlinked` (a PR a client shows open with no `ngit_links` row) or a read failed, 2 when a mapped channel cannot be audited (no NIP-34 address). `--since` (default 0) narrows the relay read. |
| Do the issue and its proposal reference each other on their own threads? | `hng ngit link --pr <id\|nevent> --card <t_xxx> [--card …] [--dry-run]` | one `link-record <pr8> <-> <issue8> \| <thread>: event <id> on n/m relays` line per thread, or `already stated by event <id>`. Both threads are read first, so a retry publishes only the half that is missing; `scripts/open_pr.sh push` runs it for the cards its commits name, and a push that landed and failed there prints this command rather than failing. |
| Why is a PR preview missing, failed or stale? | `hng preview inspect <pr> --repository <name> --json`, `hng preview list --json`, `hng preview build <pr> --repository <name>`, `hng preview clean <pr> --repository <name>` | the preview row (`status`, `tip`, `url` only while `ready`, `error`, `log_tail`, `reason`, `size_bytes`, `built_at`) — a `failed` row carries no URL and its card comment has the log tail; `hng preview serve` serves the built output; see `docs/previews.md`. |
| What does this identity advertise to clients? | `hng profile --json`, or `hng profile publish` to publish what differs | `advertise{enabled, targets, profile, catalogue, relays}` and `published[]` (`kind`, `event_id`, `content_hash`, `published_at`, `refused`, `retrying`). `publish` reports the event id per kind and the per-relay read-back (`retained`, `absent`, `superseded`). |
| Does the live Nostr plugin match this checkout's adapter? | `hng adapter status --json`; `hng adapter install` writes it | `repo`/`live` (both paths), `repo_hash`/`live_hash`, both mtimes, `equal`, `unit`, `unit_started`, `stale_import`, `problems`, `detail`; exit 1 when the copies differ or one cannot be read. |
| One preflight of all of the above | `hng doctor --json` | `ok` and `checks[]` of `{name, ok, detail, fix, advisory}`; an `advisory: true` entry (an unread config key) renders as `note` and never decides the exit code; exit 1 when any check fails. |

**`hng health`'s and `hng status`'s `outbox` block counts legs and messages, and the two
units are not the same.** `outbound_wraps` is keyed `(id, relay)`: one signed gift wrap, one
row per relay. `expired_legs` and `exhausted` are legs — a message two relays took and one
refused contributes one dead leg and no loss — while `lost` is messages: a wrap id with no
`sent` leg anywhere and nothing left that will be tried. A lost message is one line per
`(peer, relay)`, with the age of the oldest, never one per wrap; a dead leg whose message
arrived elsewhere is one line at info. A pair line's delivery clause is a fact about
`sent_elsewhere` (how many of that pair's messages have a `sent` leg anywhere), not about
`lost == 0`: `no message was sent anywhere — moving to a fallback relay or waiting out the
retry TTL` is a real state, and with no daemon running it stands for the whole TTL. Read
`lost` before reporting a lost DM, and read
`retryable` (not the raw `failed` count) before saying the queue is draining: a leg at the
attempt cap is waiting out the TTL, not being retried. A relay that never connects does not
swallow a message — the retry pass re-offers the same signed wrap to a relay from
`relays.publish` it has not been offered to yet, and only expires it when none is left.

Read-only questions are safe to run at any time: `status`, `health`, `drops`, `recent`,
`projects`, `concord channels`, `route`, `profile`, `doctor`, `adapter status`,
`ngit sync --dry-run`, `ngit reconcile --dry-run` and `ngit audit` write nothing. `hng profile publish` publishes the advertisement,
`hng adapter install` replaces the live plugin copy (after backing it up), `ngit sync` without
`--dry-run` writes tasks, comments, notices and cursors — it is what the scheduled pass runs —
and `ngit reconcile` without `--dry-run` moves the cards parked on a verdict (never a card
blocked on a person's question).

## Failure vocabulary

Every refusal is a word, and the word decides what to do.

- **blocked reasons on a message frame** (policy): `rate_limited` (a sender or rule bucket
  is exhausted), `echo` (a bot peer repeated our own recent text), `bot_reply_cap` (the
  bot-peer hourly cap), `not_allowlisted` (the rule or default is `drop`), and
  `digest_quota` (a digest overflowed and the tail was cut). A policy refusal is `final` on
  the frame — its row is never replayed — carries no content and is never retried; the row
  stays as evidence.
- **blocked reasons from routing** (the turn was not dispatched): `route_unresolved`,
  `route_invalid`, `route_key_missing`, `profile_unknown`, `profile_invalid`. These are not
  `final`: the row stays pending and the frame is re-offered, so fix the `routing`/`profiles`
  config and the stored message is delivered without anyone re-sending it.
- **refused vs dropped**: a *refused* message is `reach: drop` or carries a
  `blocked_reason`; it is what `hng drops` lists and what `health` counts as `blocked`, never
  as pending. *Dropped* with `digest_quota` means the digest quota cut it, not a rule. Both
  are final; a message never becomes deliverable by waiting.
- **pending vs delivered**: `pending` is a stored inbound row a delivery path may still take
  (replay will deliver it) and, in the bridge, a PR notice that is queued but not yet
  confirmed. `sent`/`signalled` mean the daemon took it. A reconnect replay is shaped: only
  the newest message per plane and conversation is a turn, and older ones are acked as
  context (`settled_reason: superseded`) — they stay in `history` and are *not* `drops`. A
  row that ages out of the replay window before any adapter takes it is settled
  `settled_reason: stale` by the daemon's retry pass: it stops being pending, stays in
  `history`, and `health` reports it as `N message(s) abandoned undelivered`. A
  pass exits 0 when every notice is delivered *or queued*; only `failed` and `errors` are
  delivery failures.
- **waiting vs ready**: an issue becomes a card only when a trusted npub
  (`control.trusted_npubs` unioned with the concord plane's list) publishes the `ready`
  label on it (`ngit.ready_label`). Until then its link state is `waiting`: no task, no
  worker, one channel line. With `ready_label: ""` the old rule applies — `ready` when the
  issue's author is trusted, `blocked` (held) when not, answered with
  `hng ngit answer <ref> --yes|--no --by <who>`; `authorised`/`declined` are those recorded
  answers. `deleted` means a human removed the task and the bridge will not recreate it
  without `--recreate`.
- **mentions**: a kind-1111 comment carrying a role's `p` tag (or its npub in the words), on a
  linked issue or PR, from a trusted author. The answer is the role's: the gateway's key
  becomes one reply task (keyed `ngit:mention:<comment id>`, with the thread and the
  publishing command in the body); the review role's key on a PR puts that PR's review card
  back in the queue for the tip it carries (a request older than the card's completion is
  already answered, and is recorded, not replayed); a role with no profile (the Deps Bot) gets
  a task carrying the run that answers it. An untrusted author's mention is recorded and
  ignored (`mentions: false` turns it off).
- **public mentions**: a kind-1 note or a kind-1111 comment that names the identity is answered
  in public, in the thread that asked — a NIP-10 reply to a note, a NIP-22 comment to a comment —
  and only for a trusted npub (`control.trusted_npubs` unioned with the nip01 plane's list).
  Reach decides whether a mention becomes a turn; trust decides whether the answer may be
  published, so a stranger whose rule still digests publishes nothing, and neither does a bot
  peer. A mention rule that names only kind 1 leaves every comment on `defaults` (drop):
  `kinds: [1, 1111]` is what makes the comment path reachable. A comment whose root has an
  `ngit_links` row belongs to the bridge — it answers on the card, and the daemon publishes
  nothing.
- **the heal**: a pass also re-queues a card whose PR link records a tip newer than the card's
  completion — a revision that was recorded without a re-open — reported as `healed`.

## An old epoch is not an error, it is silence

A Concord channel key is derived **per epoch** — the epoch is part of the HKDF info
(`channel_keys` → `group_key("concord/channel", secret, id, epoch)`), so a new epoch is a new key
*and* a new stream address. For a private channel the secret is that channel's own key; the
community root is the input for a public one. Nothing warns when two members are on different
epochs:

- A member holding an older invite or rekey keeps publishing under the old address with the old
  key. The wrap is well formed, so relays accept it and their client reports it as sent — while
  nothing reaches the room they think they are posting in.
- A current member can still *read* such a wrap if it is put in front of them: Armada keeps prior
  channel keys and reads history across them. What they never do is **watch that address live**.
  This daemon is stricter still — `_sync_concord_workers` subscribes only to the current-epoch
  `streams()` addresses, so old-epoch traffic never arrives here at all.
- Nothing counts it. `hng health --json` has no undecryptable figure; the nearest signal is
  `skipped_wraps` on the `hng concord` read path. `health` reads ok while half a room talks past
  itself.
- A reported "I posted and nobody replied" is an epoch question until proven otherwise, and so is
  "the bot ignores me in one channel only".
- Root and per-channel epochs move independently: a community at root epoch 1 can hold one room
  at epoch 2 while its other rooms sit at 0. Compare per channel, never per community.

What moves a member onto the current epoch: an **invite bundle** whose `channels[]` carries that
room at that epoch, or a **CORD-06 rekey blob** (`scope_id[32] ‖ epoch_be[8] ‖ new_key[32]`). A
role grant carries roles and `control_wrap` (epoch and control root), never a channel key, so
re-granting access changes nothing.

- **Never build the channel wrap yourself.** A helper that derives its own key from whichever
  invite it happens to discover drifts on the first rotation: it reports success while writing at
  an address the room no longer watches. Post through
  `hng send --to concord:<community-id>:<channel-id> --text …`, which uses the invite the daemon
  holds — one signer, one key, the same code path as a reply. A `send` the daemon answers with
  `ok: true` is exactly the shape of this failure: accepted, and unread in the room.
- **A thread reply is a NIP-22 kind-1111 comment, not a kind 9.** `hng send --reply-to <message
  id>` answers inside the thread the message arrived in: the daemon resolves the thread's root
  from its own row and publishes the comment with uppercase `E`/`K`/`P` root tags, so an answer
  to a reply still lands in the one thread. A kind 9 is flat however it is tagged, and a message
  that was not in a thread is answered flat on purpose. `concord.threads.reply: false` turns
  threaded answers off for a gateway whose rooms want flat answers.
- **To see a room's epoch, read the store.** The value lives in `concord_invites.bundle` →
  `channels[].epoch`, per channel. No verb exposes it yet: `hng concord` lists invites and accepts
  them, and its `--json` deliberately drops the bundle, so this is a store read
  (`sqlite3 … "SELECT bundle FROM concord_invites"`) rather than a command.
- If a member's epoch differs from the room's, the fix is to re-invite them to that room (or
  deliver a rekey), not to resend the message.

## The bridge's rules

- **One pass owns store, board and cursor.** Never run two passes for one channel at once
  and never edit the `ngit_*` tables to "fix" a pass. The repository is the source of
  truth; the pass re-reads it and reconciles.
- **A relay wake never decides.** The watcher subscribes, coalesces and runs the same
  `hng ngit sync` the timer runs. An event only says *something was proposed*; a revision, a
  resolution and a merge all arrive as later events, so only the pass may change state.
- **Notices are queued, then recorded.** A PR notice is written `pending` before it is
  sent and marked delivered only when the daemon took it, so a pass cut off mid-send is
  retried with the same idempotency key instead of posting twice.
- **Review tasks are keyed `ngit:pr:<event id>`.** The key is what makes a re-poll or a
  wake idempotent: the board refuses a second task with the same key. Do not rename it.

## When a card blocks, say so

- **A block is an event, not a state.** When a card enters `blocked`, post one message in its
  channel: the card id, the reason, and the question it waits on. Once, on the transition — a
  repeated poll must not repeat the notice, and a silent block reads exactly like work that never
  started, which is how a board stalls with every health check green.
- **A verdict finishes the card.** The reviewer publishes both the kind-1111 comment and the
  kind-1985 label, signed by the review identity — one act, one signature — and the bridge reads
  them and applies the verdict on its next pass: `approved` completes the review card with the
  verdict as its result (the merge is still the operator's), and `changes-requested` opens a
  **fix card** for the implementer — the findings verbatim, the
  PR, the tip the verdict covered and the push recipe — keyed on the verdict event, so a second
  round of findings is a second card and a re-read of one verdict opens none. The review card
  stays parked on the verdict; a revision reopens it for the fixed tip. The bridge signs only
  the queue words (`review-required`, `stale`); it never signs `approved` or `changes-requested`.
  A PR whose author is not in `ngit.owns` gets no fix card here, and the pass says it skipped it.
- **A merged PR's card finishes itself, and the refusal says why.** `ngit pr apply` replays the
  patches as new commits, so the bridge does not trust ancestry or a status event alone: it
  compares patch ids against the base branch too. A refusal that names what it compared (`no
  applied status names it, and no commit on master carries its patch`) means the checkout has
  not fetched the proposal — run `git fetch origin` in it — not that the merge is missing.
- **Blocked is not a failure.** It is the board asking a question; answer it with the card, not by
  re-dispatching the work and hoping.

## Changing this repository

- **The live checkout stays on `master`.** The daemon serves this clone (editable install), so a
  clone left on a proposal branch is a box running code nobody merged, and `health` stays green
  through it. `hng doctor`'s `checkout` check fails on a proposal or detached HEAD and prints the
  fix; `hng status` prints `checkout: <branch> @ <sha> (<n> behind master)` as one line. A script
  that needs a branch takes a worktree — `scripts/live_checkout_guard.sh worktree <path> [ref]` —
  never `git checkout` in the clone.
- **A card workspace cannot merge, and that is enforced.** A `pre-push` hook installed by
  `scripts/worker_push_guard.sh` refuses `master`/`main` from a card worktree, and
  `scripts/merge_pr.sh` exits 4 there. If a push is refused, push the branch and say so on the
  card — `--no-verify` is the deliberate act the guard exists to make visible.
- **Merge a PR with `scripts/merge_pr.sh <pr-id>`**, not with `git merge`: an ngit fetch prunes
  `pr/*` refs to `master`, so the branch is not there to merge. The script applies the PR to a
  fresh worktree, runs the gates on the merged tree and pushes, in one command. It refuses exit 9
  unless the PR carries an **approving** verdict from a key in the verdict allowlist — the
  repository's maintainers, `ngit.reviewers`, or the review role — that **names the tip it
  covers** (`Tip: <sha>`) and that tip is the PR's current head — the `c` tag of its newest
  kind-1619 revision, or of the kind-1618 root when there is no revision; a self-review, a
  stranger's approval, a changes request, or an approval of an earlier revision all stop it.
  A maintainer's plain comment saying to merge (`Rebase and merge`) is an approving verdict on
  its own when it names a `Tip:` or is at least as new as the event that named the head; an
  older one is refused as stale.
  The tip is read from the PR's own events, never from `git ls-remote` (this remote advertises
  no `pr/*` refs); `--tip <sha>` is the deliberate override for checking one revision. It
  also refuses a PR whose commits carry no card trailer — none at all, or one that names
  something that is not a card (exit 6) — and one whose card is not finished (exit 7: `review` or
  `done`; the PR's own card may also be the `blocked` a reviewer parks it as). Exit 8 is merged
  with the applied record missing; exit 10 is merged and applied with the issue a trailer card
  came from still unresolved (the PR record is published either way, so retry the issue record
  alone — `hng ngit resolved --card <t_xxx> --pr <pr> --commit <sha>`).
  `hng ngit merge-check <pr> --repo <checkout>` is the same card answer on its own.
- **Every commit says which card wrote it.** A `commit-msg` hook installed by
  `scripts/card_trailer.sh install` writes `Card: t_xxxxxxxx` from a card workspace and
  `Card: operator` from the operator's checkout. Write the id yourself when the work belongs to
  another card — the hook leaves an existing trailer alone — and never `--no-verify` it away.
- **Gate the merged tree.** PRs touching `README.md`, `gateway.py` or `cli.py` merge clean alone
  and can still disagree together.
- **One command per sub-procedure, output clipped at the source.** A status check costs the same
  as an answer; run four of them and you have paid for four answers.
- **Delegate sweeps to a worker and keep the decisions.** A disposable context can run the merge
  queue; the thread should hold the judgement calls.
- **Reviews are cheap — keep them.** Measured here: every review combined was ~1.4% of the tokens
  the main conversation spent on itself.

## The ngit CLI it drives

The bridge shells out to `ngit`; these are the parts it depends on, not a copy of the CLI's
manual — run `ngit skill install` for the rest.

- A **PR is created by pushing a branch whose name starts with `pr/`**. Re-pushing the same
  commit answers *"proposal has no commits after latest tip of inferred PR"* — that means the
  PR already exists, not that the push failed.
- **`ngit pr checkout <id-or-nevent>`** gets a PR whose branch is not on the remote: the
  patches ride on the PR event itself. `git fetch` will not find it.
- **`ngit issue comment` takes issues only** and refuses a PR (`ngit pr comment` is the PR
  form). Both publish NIP-22 **kind 1111** on 3.0.5 — never 1622, which no ngit release wrote.
  Do not fake one by hand and assume it lands: a hand-published comment is accepted by the
  relay and still does not appear in `ngit pr view --comments`.
- **A proposal a rebase orphaned is closed with a status event, not a deletion, and the event
  names what replaced it.** Only a proposal that will not land is closed this way; the proposal
  whose own content landed takes the kind-1631 applied record below, never a close. Merging a
  rebased branch leaves the PR's original commits outside the target,
  so it reads `open` with its content already in `master`; a kind-5 deletion is
  refused (*authored by another pubkey*). Close it with **`hng ngit closed <id> --reason
  "<why>"`**, which publishes a kind 1632 carrying the repository `a` coordinate — `ngit pr
  close` writes the same kind without that tag, so a repository reader never sees the close —
  and read it back with `ngit pr view`. The `--reason` names the successor PR id and tip:
  `Superseded by 08baeaaf (tip 3bbb86b): a re-push published a second proposal`. **Never
  publish an empty close**: `closed` with no content reads as a withdrawal and gives a reviewer
  no proposal to follow. `scripts/close_pr.sh <duplicate> --successor <id>` builds that reason
  from ngit's record and refuses to publish without one (`ngit pr close --reason`; pass the
  same reason to `hng ngit closed` when the `a` tag matters). A hand-published close passes
  `--reason` itself. Never leave a dead proposal for a reviewer to re-read.
- A **merged** proposal needs its own kind-1631: `ngit pr apply` re-signs the commits, so the
  proposal can never infer `applied`. `scripts/merge_pr.sh` publishes it after the push, and
  `hng ngit applied <id> --commit <full sha>` does it by hand (`--dry-run` shows the event).
- **The issue a card came from is resolved by the same merge.** `scripts/merge_pr.sh` also runs
  `hng ngit resolved --card <card> --pr <pr> --commit <sha>` for every non-`operator` trailer
  card; the issue is read from the store's `ngit_links` row, never from an `Issue:` line in the
  card body. No issue link is a quiet no-op, an already-resolved issue prints its event id and
  publishes nothing, and the bridge reads the record back to set the link `resolved`, post one
  channel line and complete a card still open. The same command also writes the comment on the
  issue naming the proposal and the commit (`Resolved: <commit>`) — the record is what a client
  folds, the comment is what a person reads — and it is idempotent on its own marker, so a retry
  heals a merge that published one and not the other. A `Closes #…` keyword is not the mechanism —
  `ngit pr apply` replays patches, so the line never reaches `master`.
- **The issue and its proposal reference each other while the work is open.** `scripts/open_pr.sh
  push` runs `hng ngit link --pr <id> --card <t_xxx>` once it has read the proposal back: a NIP-22
  comment on the issue naming the proposal, and one on the proposal naming the issue. Both threads
  are read first, so a retry publishes only the missing half; a push that landed and failed there
  is not a failed proposal (re-pushing would publish a revision) — run the printed `hng ngit link`.
- Read **`ngit pr view <id> --json`** for state, and judge a push by it — a self-hosted GRASP
  can fail its ref update while the ngit relay took the change.

## Traps, as rules

- **A merged adapter is not a deployed adapter.** Hermes does not import this repository's
  `integrations/hermes-plugin/adapter.py`; it loads a copy from
  `<HERMES_HOME>/plugins/nostr/adapter.py`. So `master` can carry the fix while the running
  gateway still holds the module it imported at its last restart, and every health check stays
  green. `hng adapter status` prints both SHA-256 hashes and warns when the process started
  before the copy was written (a stale import); `hng doctor`'s `adapter` check fails when they
  differ. The repair is `hng adapter install` — which backs the live copy up and never restarts a
  unit — followed by the restart **you** perform (`sudo systemctl restart hermes-gateway`).
- **A room turn's context comes from the store, not from the relay.** A gated Concord turn
  carries up to 20 preceding messages (8000 chars, 2 hours back) as Hermes `channel_context`;
  DMs and Marmot groups get none, and the trigger is still the user message. The caps are the
  plugin's `channel_context` setting (adapter side, so a Hermes config edit and gateway restart,
  not a daemon restart). The daemon only has to answer the scoped `history` op — pointing the
  adapter at a daemon too old to scope it is safe: it warns once and runs the turn bare.
- **A thread session answers from its seed, and the seed is frozen.** Where a channel sets
  `concord.threads.session: thread`, a message that quotes another gets a session of its own,
  labelled `concord:<community>:<channel>:<root>` in `hng status` (and `…#2`, `#3` once it has
  aged out and re-opened). Its first turn carries `thread_seed` — the channel as it stood when
  the thread opened, copied once — and no later turn reads the room, so a complaint that the
  agent "does not know what we just said in the channel" from inside a thread is the option
  working as designed, not a fault: point at the room's own session for channel-wide answers.
  A thread session quiet for `idle_hours` (default 72) is deleted by the next thread turn and the
  next message re-opens it; if a revived thread looks amnesiac, that is the age-out, not a lost
  seed.
- Key every `concord.projects` entry by the channel **id** (hex), or by the whole
  `concord:<community-id>:<channel-id>` string. A friendly name resolves inbound messages
  fine and looks correct, but a scheduled pass that names the channel by id cannot match it,
  so every notice fails at 03:00 while manual polls pass. A timer instance is the id alone, so
  the id keying is what lets `hermes-nostr-gateway-ngit@<id>.timer` resolve an entry that
  declares `community:` — and it must declare it, because a notice is addressed by the whole
  conversation and the id alone does not spell the community.
- A scheduled pass needs the **binary's directory on `PATH`**: the directory holding `hng`
  (a virtualenv's `bin`) and the one holding `ngit`. The unit carries both in
  `Environment=PATH`; a crontab line has to set the same thing itself, because cron's default
  `PATH` has neither and the failure only appears in the log.
- A client must **expand the configured socket path** (`~` and `$VARS`) before connecting,
  exactly as the daemon does. A literal `~` in `socket:` makes a running daemon look down.
- A worktree task needs its **branch free**: the branch must not already be checked out in
  another worktree and the target path must not exist. Prune stale worktrees
  (`git worktree list`, `git worktree prune`) before dispatching rather than forcing.
- Pin the bridge's dependency: it shells out to `ngit` and needs a version at or above the
  floor `doctor` reports. Put that version on the pass's `PATH`, not just in your shell.
- Trusted authors are `<npub>` values in `control.trusted_npubs` (and its per-plane
  lists), never names, and relays are `wss://relay.example`-style URLs in `relays.read` /
  `relays.publish` or in an announcement's own hints. Replace every placeholder
  (`wss://relay.example`, `<npub>`, `concord:<community-id>:<channel-id>`) with the
  deployment's own values; none is compiled in.
