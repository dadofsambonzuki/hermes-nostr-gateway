# The ngit bridge

Issues on a channel's repository become work on that channel's board; its pull requests are
announced in the channel. One mapping, used in both directions.

## Configuration

The channel already resolves to a checkout, a project and a board (`concord.projects`, see the
README). The bridge reads that same map: `--channel` names the conversation, the entry supplies
the rest. A systemd timer pass has nothing but the channel id — the unit instance — so the entry it
matches must be keyed by the channel id (hex). A crontab pass may instead name the whole
conversation, and an entry may be keyed by that (`channel: concord:<community>:<channel>`). A
friendly name cannot be turned back into an id without the client, so it cannot schedule a pass.
An id-keyed entry must also declare `community:`: a notice is addressed by the whole conversation,
which the id alone does not spell, so the pass refuses at the preflight rather than failing every
notice at delivery. `--repo` and `--board` override a single run and never replace the mapping — a
channel with no entry is an error, because a bridge that guessed a checkout would file work in the
wrong tree.

```yaml
ngit:
  assignee: default        # the profile a task created from an issue is dispatched to
  reviews: true            # a PR also gets a review task (never a merge)
  review_assignee: review  # profile that review task is dispatched to (a bot role)
  # relays:                # where 1618/1631 events are read; default: the repository
  #   - wss://relay.example # announcement's own relay hints, then relays.read
  lookback_hours: 168      # the first poll's floor; 0 reads everything the relay will give
  sweep_hours: 24          # every pass re-reads applied/closed this far back (0 turns it off)
  issues: true             # import kind-1621 issues
  prs: true                # announce kind-1618 PRs and kind-1631 merges
  priority: 0              # task priority for anything the bridge creates
  max_new: 20              # new tasks per poll; the rest wait for the next one
  max_prs: 10              # PR messages per poll; the rest wait for the next one
  maintainers: [npub1...] # keys whose 1631/1632 status events are accepted; the repo
                           # announcement's maintainers are added, and empty accepts none
  maintainer_revisions: true  # a kind-1619 revision from any maintainer above (or the
                           # announcement's) moves the PR's tip and re-opens its review, as
                           # the merge guard reads it too; false accepts only the PR's author's
  reviewers: [npub1...]   # extra keys whose `Verdict:` comment may finish a card AND permit a
                           # merge, in addition to the repository's maintainers (who always
                           # count) and the review key (see "A merge needs a second signature"
                           # in working-on-this-repo.md)
  verdicts: true           # false = read no verdict and finish no card by one
  labels: true             # publish the bridge's queue words as a NIP-34 label (see below);
                           # the verdict words travel with the verdict, signed by the review role
  ready_label: ready       # an issue is queued only when a trusted npub labels it this
  mentions: true           # an @mention in an issue/PR comment becomes a reply task
  mention_assignee: default  # profile a mention reply task is dispatched to
  reply_secret_file: /path/to/reply.json  # key a reply is signed with; default identity.secret_file
  verdicts: true           # publish the review card's verdict on the PR as a kind-1111
                           # comment and a kind-1985 label, signed by the review role;
                           # inert until the key below
  # review_secret_file: /etc/hermes-nostr-gateway/review.json
                           # the review role's key (nsec or hex): outside every checkout,
                           # mode 0600 -- the same rule as --nsec-file below
  watch: true              # the daemon wakes a pass on a mapped repo's event (see below);
                           # default on once `assignee` is set, `false` is the timer alone
  watch_debounce_s: 30     # coalesce a channel's events this long before the pass
  # repositories:          # checkouts watched without a channel (the deps bot's): their PRs
  #   - name: attestr      # are linked, their comments read, their cards filed on `board`.
  #     path: ~/Projects/attestr   # Nothing is announced -- there is no conversation -- so
  #     board: gateway     # the card is the record. `name` is the wake/scheduler token.
  #     reviews: false     # their review card is the deps pipeline's: no second one
  #     issues: false      # and the checkout's own issues are not this queue's work
  previews_root: ~/.local/state/hermes-nostr-gateway/previews  # where built previews live
  previews_listen: 127.0.0.1:8477  # `hng preview serve`'s loopback listener
  previews:              # static PR previews, keyed by repository name; see docs/previews.md
    mastery:
      build:
        command: npm ci && npm run build
        output: dist
      public_url: https://preview.example/mastery  # /p/<pr>/<token>/ is appended
```

Trusted authors are the control pane's (`control.trusted_npubs` unioned with
`control.planes.concord.trusted_npubs`). They are who may authorise an issue (by labelling it
`ready`), whose mentions become reply tasks, and — with `ready_label: ""` — whose issues are
queued on sight. With no trusted npubs configured nothing is queued automatically, and nothing
is guessed: every issue is held, and a PR is held unless its author is also a maintainer of the
repository (the announcement's own list, unioned with `ngit.maintainers`). The other two
allowlists are per event type, because a repository tag is not an author: `maintainers` (the
announcement's own maintainers are unioned in) own kind-1631/1632 statuses, and `reviewers`
own kind-1111 verdicts — with the verdict list *inherited from the maintainers*, because whoever
may push to a repository owns its PRs' word too. `ngit.reviewers` names the reviewers who are not
maintainers, and the review role's own key is always in the list. Both are applied in the relay
filter and again on the parsed event; `verdicts: false` trusts nobody. A revision is accepted
from the PR's own author, or from any maintainer when `maintainer_revisions` is on (the
default); `false` restores the root-author-only rule, on both the pass and the merge guard.

The repository address is read from the checkout itself (`ngit repo --json`, the kind-30617
coordinate). Nothing about a particular box is compiled in.

### Repositories with no channel

A repository this bot writes to but never announces — the dependency bot's checkouts, filed on
a board and posted nowhere — is configured under `ngit.repositories` instead of
`concord.projects`: a `name`, the checkout's `path`, and the `board` its cards queue on. It is
the same pass, with `Target.conversation` empty: PRs are linked, review cards filed, verdicts
applied, merges closed and a comment that names a role becomes a reply task — but no notice is
queued (there is nowhere to deliver one), so the link is written `signalled` rather than
`pending` and the card is the whole record. `hng ngit sync --repository <name>` runs one, and
the daemon's watcher names the entry `repo:<name>` when an event arrives for it. Without this,
a comment on such a repository's PR is published and read by nobody: the mention subscription
is kind-1, and the bridge's comment pass only reads roots it has linked.

## Running it

A systemd timer per mapped channel, on the host that holds the checkout and the gateway. The two
units ship as one template pair:

- `deploy/hermes-nostr-gateway-ngit@.service` — `Type=oneshot`, one pass, the unit instance is
  the channel id, and `LoadCredential=nostr_secret:/etc/hermes-nostr-gateway/identity.json` hands
  it the same identity the daemon reads. That is why the pass runs from a timer rather than from
  crontab: a user crontab has no `$CREDENTIALS_DIRECTORY`, so an `identity.secret_credential`
  would fail every scheduled pass while the daemon looked healthy. One credential form, no second
  copy of the key.
- `deploy/hermes-nostr-gateway-ngit@.timer` — every ten minutes, `Persistent=true` so a tick
  missed while the host was down runs at the next opportunity, and `RandomizedDelaySec=30` so
  instances due on the same minute do not start together. A pass that hangs is killed by the
  service's `TimeoutStartSec`, not left running into the next tick.

Install the pair once, then enable one instance per mapped channel id:

```sh
sudo install -m 0644 deploy/hermes-nostr-gateway-ngit@.service \
    deploy/hermes-nostr-gateway-ngit@.timer /etc/systemd/system/
sudo systemctl daemon-reload

sudo systemctl enable --now hermes-nostr-gateway-ngit@<channel-id>.timer
sudo systemctl enable --now hermes-nostr-gateway-ngit@<other-channel-id>.timer
```

The instance name is the `concord.projects` entry's `channel:` as written when it is keyed by id
(hex). `systemctl list-timers 'hermes-nostr-gateway-ngit@*'` shows each schedule and its last and
next run; `hng doctor` counts an enabled instance as that channel's pass and names the unit, once
the entry declares `community:` — without it the pass cannot address the channel from the id
alone, and the doctor says so instead of going green.

Crontab still works, and still counts in `hng doctor`, for a host that prefers it:

```cron
*/10 * * * *  cd /path/to/gateway && PATH=<dir holding hng>:<dir holding ngit>:$PATH hng --config <config> ngit sync --channel concord:<community>:<channel> --json
```

A crontab line cannot carry a systemd credential, though: with `identity.secret_credential` set,
the timer is the only scheduler that works, so that host should not keep both.

### Cutover, in the order that never leaves the bridge unscheduled

1. Check the credential the daemon already uses is there and root-owned:
   `sudo ls -l /etc/hermes-nostr-gateway/identity.json`.
2. Install the pair and enable one instance per mapped channel id (above). Both schedulers now
   run; the config still says `secret_file`, so nothing changes yet, and `hng doctor` is still
   green.
3. Remove the ngit crontab lines (`crontab -e`). The timers are the floor now.
4. In `config.yaml`, replace `identity.secret_file: …` with `identity.secret_credential:
   nostr_secret`, then `sudo systemctl restart hermes-nostr-gateway`. A crontab pass would fail
   from here on; a timer pass does not.
5. Prove the credential once by hand:
   `sudo systemctl start hermes-nostr-gateway-ngit@<channel-id>.service` and read
   `journalctl -u hermes-nostr-gateway-ngit@<channel-id>.service` — the pass reports what it
   did, and `identity` is the check that would have failed under cron.
6. Confirm an unattended tick does the same: `systemctl list-timers
   'hermes-nostr-gateway-ngit@*'` shows last and next run; the journal for that instance shows
   the same report without anyone starting it.
7. `hng doctor` is green, naming `systemd timer hermes-nostr-gateway-ngit@<channel-id>.timer`
   for every mapped channel.

Steps 2–7 are the operator's: the units ship here, but nothing installs, enables, starts or
rewrites the host's config on its own.

Exit code 0 means every message reached the channel **or is queued and waiting for the daemon**
(the report says which); 1 means something was refused or could not be read, and the report
says what; 2 means the run was refused before any pass work — bad configuration (no assignee,
no mapping, no board) or an unusable `ngit` — and the bridge did not touch anything.
`--dry-run` reports what would happen and writes nothing — the first run against a live
channel should be one.

Configuration is checked first: a missing `ngit.assignee`, an unmapped channel or a board that
is not there is the operator's to fix and does not depend on what is installed, so it is
refused before the host is read at all. Then, because the bridge shells out to `ngit`, that
binary is a pinned dependency: **3.0.4** or newer, on `PATH`. A missing or older one fails at
the preflight of `hng ngit sync` with the binary name, the floor and an install hint, not in a log
hours later. `hng doctor` checks the same floor, plus the mapping, the project and board bindings,
a scheduled pass for every mapped channel (an enabled systemd timer instance or a crontab line)
and the watcher's own state; every failing check names its fix.

The better long-term shape is a live subscription off the daemon's read path, once the daemon is
stable; `hng ngit sync` is the smallest thing that is useful today and does not block that. The
daemon now offers that subscription as a *wake* — see "Waking the pass" below. Cron stays,
because a subscription can replace the wait, not the decision.

## Waking the pass

The timer is the floor: every ten minutes the pass runs, whatever happened. The daemon can also wake
a pass as soon as something changes, so a new issue or a revised PR shows up in seconds instead
of up to ten minutes.

The wait moves; the decision does not. A relay event says something was *proposed* — a revision
is another event, an issue can be resolved or reopened later, and a merge is a kind-1631 that has
to be matched against the branch. Only the repository says what is true, and only
`ngit issue list --json` and the checkout's refs say it. So the watcher subscribes, coalesces,
and runs `hng ngit sync --channel <conversation>` as a child process: the same command the timer
runs, with the same store, cursor and idempotency keys. It never writes the board, the outbox or
the store and never moves a cursor, so there is still exactly one writer to each; the one thing
it reads is the link table, for the issue and PR ids a comment can name.

What it subscribes to:

- kinds 1621 (issue), 1618 (PR), 1619 (PR revision) and 1631 (applied), under
- a `#a` filter naming only the mapped repositories — the `concord.projects` entries that declare
  a board, resolved through their checkout's own `ngit repo --json` address — never a kind on
  its own and never the whole relay;
- and **separately**, kind 1111 comments under a `#K` filter — the root's kind, an issue or a
  PR. A comment cannot ride in the first filter: `ngit issue comment` and `ngit pr comment`
  publish NIP-22, whose event carries root `E`/`K`/`P`, parent `e`/`k`/`p` and **no `a` tag at
  all**, so a `#a` subscription can never match one. Comments are attributed to a repository
  locally, by that root id: the ids the pass has already linked (`ngit_links`) are read when
  the plan is built, and an issue or PR event that arrives while listening teaches its own id.
  A comment whose root is not known here wakes nothing and waits for the scheduled pass.

1619 is in that list on purpose: a revised PR is a new 1619 event, and a watcher that ignored it
would leave the review task's brief stale until the next scheduled pass.

Where it listens is the pass's own rule: `ngit.relays` when set, otherwise the repositories'
announcement relay hints and then `relays.read`, capped at eight. Listening somewhere the pass
does not read would wake it for events it will not see; listening only on `relays.read` would miss
the grasp servers a NIP-34 repository actually publishes to.

**When it starts.** The plan names a conversation per target, and a channel is known only once
the concord plane has read the community it lives in. That read can outlast the daemon's startup
grace (it walks every joined community and relay), and later refreshes can bring more channels,
so the plan is rebuilt whenever the set of joined streams changes: the watcher starts when the
first plan has targets, and a plan whose targets or relays differ stops the old watcher and its
read workers and starts a new one. Until then `hng status` reports `ngit_watch` with the reason
(for example `no mapped channel has a joined stream yet`), and the ten-minute pass is unaffected.
A plan built once at boot and never rebuilt would idle until the next restart even though the
channels arrived a minute later.

Debounce and single-flight:

- a channel's events are coalesced for `watch_debounce_s` (30) after the last one, with a ceiling
  of four intervals so a steady trickle still gets a pass rather than none;
- one pass per channel at a time; an event that arrives while a pass is running earns one more
  pass after it finishes, never a concurrent one;
- the same event from three relays, or replayed by a resubscribe, is one wake: event ids are
  remembered in a bounded set, and a wake is a flag rather than a queue.

Failure is the floor's job. A pass that cannot run (no `ngit`, a locked board, a moved checkout)
is logged and reported in `hng status`, and the next scheduled pass is unaffected. A daemon restart
loses every pending wake and nothing else: whatever the watcher missed is exactly what the next
ten-minute pass reads.

```yaml
ngit:
  watch: true             # default: on once ngit.assignee is set; false is the scheduled
                           # pass alone
  watch_debounce_s: 30    # coalesce a channel's events this long before running the pass
```

`hng status` prints the watcher — channel repositories, relays, passes woken, wakes still counting
down — and `hng status --json` carries the same under `ngit_watch`. `hng health` notes it when a
watcher was asked for but is not subscribed.

Two operational notes:

- **The sandbox.** A pass woken by the daemon is a child of the daemon and inherits the unit's
  restrictions. With `ProtectHome=read-only` the boards directory must be writable
  (`ReadWritePaths`, as the shipped unit does): otherwise every woken pass fails to write its task
  while a timer pass — which is its own unit and has no such restriction — keeps working, which is
  a confusing half-failure to diagnose.
- **Overlap between the timer and a wake.** A timer pass and a woken pass can interleave for one
  channel. Tasks and notices carry idempotency keys, so the ordinary outcome is still one task and
  one notice; the board's check-then-insert is not atomic, though, so a duplicate is possible in
  that window. It is the same window a slow pass already has, and the alternative — a lock shared
  with the scheduler — would mean changing the pass, which this deliberately does not do.

## Inbound: issues as work

- A kind-1621 issue becomes a task with the issue's subject as its title and its body, author
  npub and nevent in the description. The idempotency key is `ngit:issue:<event id>`, so a
  re-poll cannot create a second task for the same issue.
- The issue id is a **dedupe key, not an identity**. A human may file a second task for the same
  issue; the bridge only refuses to duplicate its own.
- A NIP-22 kind-1111 comment becomes a task comment, in `created_at` order, once (tracked per
  comment id). A comment added later is appended; nothing is rewritten. The kind is 1111
  because that is what `ngit issue comment` and `ngit pr comment` publish on 3.0.5 — no ngit
  release ever wrote 1622. Only a trusted npub's comment, or the issue author's own, is copied:
  a comment is instruction-bearing text on the card, and a stranger does not get to write one.
  The rest are recorded as seen and skipped, not re-read every poll.
- **An issue is queued only when a trusted npub labels it `ready`, not when its author is
  trusted.** A label is either a kind-1985 event targeting the issue (`e`) or a NIP-34 `t` tag
  on the issue event itself (`ngit issue create --label ready`, GitWorkshop), and either way
  its author must be in the control pane's trusted set for the concord plane — for a `t` tag
  that author is the issue's own pubkey. Any NIP-32 namespace counts — the gate reads the `l`
  tags directly rather than the `#t` rule the PR review column uses, so whichever editor
  a maintainer labels with (`ngit issue label`, a client) is honoured. Until one exists the
  issue is recorded as `waiting` — no task, no worker — and the channel gets one line naming the
  issue and the missing label; the link's own state is what stops that line repeating on every
  poll. When the label appears, the card is created `ready` and the usual notice follows. The
  issue's own author is not consulted at that point: a trusted person reading the issue and
  saying "work on this" *is* the authorisation, and it is published where the contributor can
  see it rather than in a channel they cannot. `ready_label: ""` restores the old rule (a
  trusted author's issue is created on sight; anyone else's is held and asked about).
- A trusted author's issue is created `ready` and the channel gets one notice,
  `issue <nevent> -> <task id>`.
- Any other author's issue is created `blocked` and the channel gets exactly one question naming
  the issue, the author, the nevent, the task and what a `yes` would do. The question is queued
  and the link stays `held` until the daemon takes it, so it is asked once when the channel is
  reachable and retried when it was not — and the idempotency key stops a retry becoming a
  second question. This path is what `ready_label: ""` (and every link written before the
  gate existed) uses.
- `max_new` bounds how many tasks one poll creates; the rest are counted as deferred and picked
  up by the next poll. A backlog or a spam run cannot fill the board and the channel at once.

## Mentions: answering one in the thread

An @mention of the gateway in an issue or PR comment becomes one reply task
(`mention_assignee`, else `assignee`), and nothing else in the repo does. The detection is the
NIP-27 `p` tag naming a role's key on a kind-1111 comment whose root the bridge has linked.
The read is made by those keys (`RelayLabels.comments_to`, one `#p` filter each), not by the
linked roots: the addressing is the instruction, so a comment on any linked root is found
however many roots the repository has — a read built from the roots has to be capped to fit
in a REQ, and a cap takes whichever links are not in it. A comment that names no role in a
`p` tag is not addressed to one, whatever the words say: there is no filter for a name in
prose that does not also read every thread. Only a trusted npub's mention becomes a task: a
stranger can already file an issue, and a mention must not be a second way to spend a worker
turn. Refused mentions are recorded with no task, so the decision is made once.

The task carries the comment, the root nevent and the comment id, and the exact command that
publishes the reply in the thread — `ngit issue comment … --reply-to <comment> --nsec-file
<key>`, or the `pr` form — signed with `reply_secret_file` (default `identity.secret_file`,
the gateway's own identity). The wording is the worker's; the bridge does not answer for it.
`mentions: false` turns the feature off, and a deployment whose identity is a systemd
credential rather than a file leaves `reply_secret_file` empty, in which case the task says
the reply cannot be published and why.

## Roles: who a comment can address

The gateway is not the only identity a person can address. Every role the installation defines
is resolvable from the same comment, and `roles.roles_from_config` builds the list from keys
config already names — so enrolling a bot is naming its key, not maintaining a second registry:

| Role | Key from | Answer |
|---|---|---|
| `gateway` | `identity` | a reply task: the profile answers in the thread |
| `review` | `ngit.review_secret_file` (through the same reviewer derivation the verdict gate uses) | the PR's review card goes back in the queue — a verdict, not a message |
| `deps` | `deps.signer` | a task carrying the run its answer actually is: `hng deps run --repo <name>` |

The resolution is `roles.addressed`: the `p` tag on a comment the read has already matched
(role order decides one that names two of ours — the gateway first, the general profile
answering is the safe default), and a `nostr:npub…` reference in the words still settles which
role a matched comment is for. The gate is the same one on every plane — `control.trusted_npubs`
— because authorisation is a property of the person, not of the transport. A plane that learns
to read a new kind of message calls `addressed` and the gate; it does not grow its own rule.

A request that names the review role on a PR is the transition a revision makes: the card goes
back to `ready` for the tip the PR carries, with the review brief and a comment naming the
requesting comment. A request older than the card's own completion is answered already — the
review it asked for happened — so it is recorded and not replayed; re-queuing it would review a
tip nobody asked about. A role with no profile of its own (the Deps Bot) gets a task that says
what to run and to comment back with what it did, because its answer is a run.

## Answering a held issue or PR

```bash
hng ngit answer <task-id|nevent> --yes --by <npub>
hng ngit answer <task-id|nevent> --no --by <npub> --reason "..."
```

- Only a trusted npub (the control pane's, for the concord plane) can answer: filing an issue
  or opening a PR does not authorise it.
- A `yes` promotes `blocked -> ready` and writes an audit comment naming the npub and the time;
  the link state becomes `authorised` (an issue) or `signalled` (a PR, whose review card then
  behaves exactly like one made for a trusted author). Answering again changes nothing.
- A `no` leaves the task blocked, records the reason as a comment, and marks the link
  `declined` so the issue/PR is never asked about again. A declined card is never released by
  a merge premise, either: only an accepted state may be waiting on a fact.

## Outbound: PRs signalled for review

**The card is the queue, the PR is the record.** One PR root — the kind-1618 that opened it —
maps to exactly one task for the life of the PR. A re-poll, a retry, a second proposal for the
same branch and a revision all land on that one card; none of them makes a second.

- A kind-1618 event posts one message — the PR's subject, its author npub, the branch and the
  nevent, "ready for review" — and creates one **review task** on the board, keyed
  `ngit:pr:<root event id>`. Deduped by PR root (`ngit_links`), so the same PR is never
  announced twice, and the idempotency key means a re-poll cannot make a second task either.
  A re-push that a client published as a *second* 1618 is folded back onto the root (same
  author, same source branch) and read as a revision: the oldest proposal is the root, because
  that is the event the PR opened with. The folded proposal still gets a **row of its own** —
  `state = skipped: folded onto <root>`, `detail.folded_into` naming the root and the task id
  the root's card — because it is still a proposal on the relay: `ngit pr list` shows it open
  and `ngit merge` accepts it. **The fold does not outlive its root.** A proposal that a status
  in the same poll already finished is never folded — the supersede (close the bad root,
  republish the branch, seconds apart) reaches one poll as one feed, and folding there would
  hand the live proposal to a dead root — and a row already folded onto a root that is later
  **closed** is released: the alias is read as a root of its own, with the card and the notice
  the brief needs, from the row's own note. Only a close releases, because a merge is the work
  landing: a duplicate that outlived a merge is history, not a proposal to queue. **A PR's
  author is gated exactly as an issue's**: a
  trusted npub's PR -- or a repository maintainer's -- gets the `ready` review task; anyone
  else's is created `blocked` and the channel gets one question naming the PR and the command
  that answers it. A review task
  checks code out and runs its tests, so nothing does that on a stranger's word.
- A **revision** is an event, not an observation: kind 1619 (`E` names the PR, `c` the new
  tip), or a republished proposal carrying the same `E`/`P`/`c` tags. It reopens the PR's one
  card — `review`/`done` -> `ready` — with one comment naming the new tip and the event that
  moved it, and with the review brief rewritten for that tip (a fix round left the fix brief
  behind). That brief is a **re-review's** brief: it opens with the earlier verdicts, the tips
  they covered and their findings in their own words, names the PR's thread and the card's,
  and — when the last verdict asked for changes — makes its findings a per-finding checklist.
  See "A re-review reads the history first" in [`decisions.md`](decisions.md). A card already
  `ready` or `running` only gets the comment and the brief (the
  queue, or the worker reading it, now knows which tip is current); a `blocked` card is
  waiting for a person unless the bridge itself parked it (`Verdict:`/`Revision:` in the
  reason), in which case the revision reopens it; an `archived` one is left alone.
  A branch that moved without an event changes nothing: the tip the bridge knows is the tip
  an event published.
- **Reopening is not a fresh start in every respect.** `consecutive_failures` is reset — the
  attempt is new — but `model_override`/`provider_override` are untouched: a person pinned
  that card, and a revision is not a channel-config change. The profile's own model still
  decides every card that was never pinned.
- A revision is filtered before it can reopen anything. A PR the bridge never announced has
  no card to reopen; an `applied` PR is final — a late update event cannot revive it, and the
  merge commit is written on the row as soon as the merge is seen, so a notice still queued
  does not leave a window; and a revision older than the tip the row already knows is a relay
  replay, not news. **A revision is accepted only from the PR's own author or, with
  `maintainer_revisions` on (the default), from any of the repository's maintainers**, and a
  merge status only from a maintainer; a close may come from either. Those checks run on the
  event's own `pubkey` as well as in the relay filter, and a future-dated event or a `c` tag
  that is not a hex commit is dropped before it can reach a card or a brief.
- The task is titled `Review PR <first 8 of the root event id>: <subject>` and its body names
  the PR's event id and nevent, the repository address, the author, the source branch
  (`branch-name`) and the target branch — NIP-34 carries no target tag, so it is the
  checkout's default branch, read from git. The brief: check the proposal out
  (`ngit pr checkout <nevent>`), read the diff, run the repository's gates (`ruff check`,
  `pytest`), report a verdict with reasons. **It never merges**: merging is the operator's,
  or a follow-up task. A blocked card carries the same brief, so `hng ngit answer --yes`
  releases it into the review lane without a second edit.
- The notice names the task (`review task <id>`) instead of a second message announcing it.
  One PR, one channel event.
- `ngit.review_assignee` (default `default`) is the profile the task is dispatched to and
  `ngit.priority` its priority. A bot host points it at the review role's own profile, which
  carries the identity that signs the verdict (see "Bot identities and profiles"). The bridge
  writes no model on the task: the board's default,
  then that profile's own model, decides, so a review costs whatever the profile costs and
  there is no second place to keep a model in step. A task that needs another model is moved
  on its own (`hermes kanban set-model <id> <model> --provider <p>`), which is the operator's
  call, not the bridge's.
- A kind-1631 event for a PR this bridge announced posts one follow-up, `merged as <commit>`
  (NIP-34's `merge-commit` tag, or `merge-commit-id` — the spelling ngit 3.0.4 actually
  publishes, one oid for a merge commit and every commit the push added for a fast-forward —
  or the first `applied-as-commits` value when the proposal was applied as patches), and
  **completes every card the PR owns** — the bridge's review task, a re-review filed by hand
  under the brief's title, and any duplicate history left behind — with a result naming the
  merge commit and a comment saying what landed. A merge that arrives for a card already
  completed is a no-op: nothing is written twice. A 1631 that names **no commit** is not
  evidence and completes nothing: the card stays open and the pass says why. The merge is
  also written on the link, and the guard pass reads it back: a card that could not be
  finished when the merge was seen (a locked board) is finished later, even though the event
  is by then behind the cursor.
  The bridge never publishes this one itself — it cannot know what a merge left on master — so
  the merge helper does: `scripts/merge_pr.sh` publishes the 1631 after its push
  (`hng ngit applied <pr> --commit <sha>` by hand). It must carry the repository `a`
  coordinate, because that is the filter this feed is read with: a status without it is stored
  by the relay and seen by nobody here.
- **A merge made off-box publishes the issue's record here.** GitWorkshop's merge button
  publishes the proposal's applied status and nothing about the issue the work answered: the
  issue→card join is `ngit_links`, which that tool cannot read, so the issue stayed `open`
  after work that had landed. The pass closes it from what the status does carry — the commit —
  and from the `Card: t_xxxxxxxx` trailer every mergeable commit has (`card_trailer.sh`). A true
  merge is read through its second parent (`git log <merge>^1..<merge>^2`); a replay has no
  merge commit, so the status's own `applied-as-commits`/`c` list is the set. Per card with a
  linked issue that is not already resolved, the pass publishes the same kind-1631
  `pr_status.publish_resolved` builds for `merge_pr.sh` — same full commit, same `a` tag, signed
  by the gateway identity (a maintainer, so the bridge reads its own record back) — and then the
  ordinary resolution walk moves the link, posts one channel line and finishes a card that is
  still open. It is idempotent against the issue's own status: `pr_status.resolved_by` reads
  `#e` for the issue before signing, so a merge `merge_pr.sh` recorded and a merge this pass
  recorded converge on one event whichever ran first. It runs only on a maintainer's status (a
  stranger's is still ignored), never guesses a commit (an absent one, after one best-effort
  `git fetch origin`, is an error line), skips `Card: operator`, and does nothing for a card
  with no issue link. This is the one case where the bridge is a writer of a repository record;
  why is [`decisions.md`](decisions.md), "A merge made elsewhere is resolved by the bridge".
- **The issue and its proposal name each other on their own threads.** A card that came from an
  issue produces a comment on the issue naming the proposal, and one on the proposal naming the
  issue, as soon as the proposal is published: `scripts/open_pr.sh push` runs `hng ngit link`
  with the cards its commits name, and `ngit_thread` reads both threads first, so a retry
  publishes only the half that is missing. A merge then publishes, beside the kind-1631, one
  comment on the issue naming the proposal and the commit `master` points at — the status is what
  a client folds, the comment is what a person reads. Both are NIP-22 kind 1111, the kind ngit
  itself publishes (1622 is a kind no ngit release wrote); neither is a close, because NIP-34
  spells 1631 *resolved* for an issue and 1632 *closed*, and a close after a merge would say the
  work will not be done. Two writers, one comment: `scripts/merge_pr.sh` and the pass's off-box
  resolver call the same `ngit_thread.publish_resolution`, and a merge whose comment did not
  publish heals on a retry. Why is [`decisions.md`](decisions.md), "The issue and its proposal
  reference each other, on both threads".
- **`applied` has two witnesses: the record and the content.** The record is the kind-1631
  above. The other is the checkout, because `ngit pr apply` replays a proposal's patches as
  **new** commits — the tip the PR event names never becomes an ancestor of the branch it
  landed on — and a merge route is not obliged to publish a status. So for every PR the
  record leaves open, the pass asks the checkout (`applied.py`): is every patch the proposal
  adds already on the base branch (`git patch-id`), or the proposal as one patch (a squash)?
  If it is, the PR is applied without a status event: the channel gets one
  `applied as <commit> (its patch is already on <base> …)` line instead of a second "ready
  for review", every card it owns is completed by the same path a recorded merge takes, and
  the comment says no status names it so a reader checks the commit. Ancestry is checked
  first, and is the whole answer on a forge that fast-forwards. The answer is stamped on the
  link with the tip and base it was read at, so a pass with no news costs one `rev-parse`.
- **`done` requires `applied`.** A PR card whose PR is still open cannot be completed by anyone
  — not the agent's `kanban_complete` tool, not `hermes kanban complete`, not `--force`.
  The bridge installs a guard on the board (`ngit_guard`): one row per PR card in
  `ngit_pr_guards` and one `BEFORE UPDATE OF status` trigger whose message is the refusal a
  person reads (`PR <short> is open at <tip> -- <what was compared> -- a merge completes a PR
  card, and a reviewer's approving verdict finishes a review card`). A merge releases the
  guard (the commit is the proof) and the completion succeeds; an approving verdict releases
  it too (the verdict is the review's proof); a close keeps it refusing and names the closing
  event. The refusal carries the evidence the pass used — `no applied status names it, and no
  commit on master carries its patch (1 compared against 12 since 9b52622)` — so "open" is
  never printed about a PR whose content is on the branch without saying what was checked. A
  card with no PR link — ops, docs, a fix card — is untouched.
- **A verdict finishes its card.** The reviewer records the verdict as a comment and **parks
  the card** with `kanban_block`, the first line of the reason being `Verdict: approved` or
  `Verdict: changes-requested` and the tip it covers. That park is a hand-off, not a
  question: the bridge reads the newest verdict from the PR root and applies it to the card
  the verdict covers — `approved` **completes** it with the verdict as the result (the merge
  is still a person's), and `changes-requested` **opens a fix card** for the implementer,
  carrying the findings verbatim and keyed on the verdict event (`ngit:pr:<root>:changes:<event>`).
  The review card itself stays parked on the verdict it answered; a revision reopens it for the
  tip the fix leaves. The same pass publishes the label, so the board and the PR cannot disagree
  about which verdict they answered. A card blocked on a real question is never finished or
  re-queued by a verdict: only one the bridge parked (a `Verdict:`/`Revision:` reason) or a card
  in the `review` lane is touched.
- **The fix is its own card, and the push ends it.** A fix card carries the verdict's words, the
  PR, the tip the verdict covered and the push recipe; `ngit.review_fix_assignee` routes it
  (`ngit.assignee` by default). The worker fixes on the PR's own branch, gates, publishes a
  revision — the full patch set, never a delta — and completes the card with the new tip. A
  worker that parks with `Revision: <tip>` instead is finished by the bridge, which reads the
  same news, and the review card goes back to the review queue with the review brief for the tip
  the PR carries. A fix card carries no `done requires applied` guard (its work is a pushed
  revision, not a landing) and a merge finishes one that is still queued.
- **Only for the PRs this instance owns.** `ngit.owns` names the npubs an instance speaks for —
  the gateway's own identity by default. A changes-requested verdict on a PR authored outside
  that list opens nothing: the fix belongs to the queue that can push to the branch, so two
  instances watching one repository do not both queue it. The pass says once, per verdict, that
  it skipped the card; the label is still published, because it is the public half.
- **A verdict the pass has already gone past is reconciled on demand.** The pass reads a
  verdict only for a PR the poll carried, so a verdict that arrived while the bridge was down
  — or before it applied verdicts at all — sits behind the cursor and is never read again.
  `hng ngit reconcile --channel <id>` reads those PR roots again and applies the same rule;
  `--dry-run` first, and a second run moves nothing. See "A verdict the pass has already gone
  past" under the label section.
- A kind-1632 **closed** status is not a merge and never completes a card. The PR's cards are
  blocked with `block_kind=dependency`, a comment naming the closing event, and a guard that
  refuses completion — a person decides whether the work is re-filed, re-proposed or dropped.
  A queued "ready for review" line for a closed PR is dropped rather than posted. A close of a
  duplicate names the successor in its `--reason` (`scripts/close_pr.sh` builds it); the
  bridge's comment quotes the closing event, so an empty close leaves a reader nothing to
  follow.
- **A status is read twice: by the repository's `#a`, and by the PR's own `#e`.** NIP-34
  addresses a status to a PR, and `ngit pr close` publishes `e`/`alt`/`p` with **no `a` tag at
  all**, so a read filtered by the repository address never sees it — which is how a merged or
  closed PR kept its card `open` until an operator hand-published a signed status. The pass
  makes a second fetch of kinds 1631/1632 filtered by `#e` over the PR ids its link table
  already holds (open ones only: applied and closed are final), and folds it into the same
  feed, deduped by event id. `limit` counts events, not roots, so that fetch asks about the
  ids in chunks of eight — a single filter over fifty roots lets a relay spend its read-ahead
  on the first few roots' statuses and stop, and the close that goes missing is the one at the
  back of a busy history. It is not bounded by the cursor on purpose — a status
  behind the cursor is the one the `#a` read stopped looking for — and it is safe to widen
  because a status is attributed by its root id: one naming a PR the board does not link is
  discarded, never acted on. The `#a` filter on 1618/1619 is unchanged: a proposal with no
  `a` cannot be attributed to a repository, and the filter is what keeps the pass from reading
  every ngit repository's PRs.

  The `max_prs` budget is for news: a merge or a close the link row already records still runs
  (a card that could not be closed on a locked board closes later) but costs no budget. The
  poll re-reads everything after the cursor, which stops at the first deferred event, so on a
  repo with a long merged history the recorded statuses outnumber the budget many times over —
  charging for them put a status from today behind the oldest twenty-five for ever.
- A card whose own premise is `after PR <short> merges` (or a `blocked on … PR <short>` line
  that names the merge) is **released** when the merge lands, with the commit named in the
  comment: the fact it waited on is now true. A blocked card that merely mentions the PR is
  left alone — a mention is not a premise, and any human condition in the released card's body
  still stands.
- A PR first seen *already* applied gets one message, the merged line — not a fake "ready for
  review" followed by a merge, and not a replay of history. There is nothing to review, so no
  task is made. A PR first seen already **closed** gets one closed line, and no task.
- The two halves fail independently. A task that cannot be made (a locked board, a missing
  database) still gets the PR its notice, with `no review task: <why>` as the last line; the
  cursor does not move past it, so a later poll makes the task and posts nothing — the
  channel is not told twice. A message that cannot be delivered leaves the link `pending`
  and is retried, task and all, on the next poll.
- A merge for a PR the bridge never announced posts nothing: the bridge narrates what it
  watched, it does not dump the past into a channel.
- The author is named in every message, including PRs this gateway opened itself.
- `max_prs` bounds both halves of a poll: how many new notices it decides on, and how many
  queued ones it hands to the daemon. The first run, or a catch-up after a long outage, must
  not dump a month of merges into a channel; the remainder is counted as deferred and picked
  up on later polls.
- **Every pass re-reads the status kinds over a trailing window.** The cursor is a watermark on
  what a poll *reached*, not proof that it delivered everything before it: a kind-1631/1632
  that reaches a relay after the poll whose window covered its timestamp would otherwise sit
  behind the cursor for good, the link staying `signalled` while the board keeps obeying it. So
  each pass also asks the same relays for `kinds=[1631, 1632]` with the repository's `a` tag,
  from `now - ngit.sweep_hours` (default 24), and folds what it finds into the same merge and
  close walk. **Status kinds only** — never a proposal or a revision — so the sweep cannot make
  a card or post a "ready for review" line, and every transition it drives is idempotent: a
  close on a `merged` link is skipped, a second close writes the same state, a card already
  blocked is not blocked again, and a notice already sent cannot be queued twice. It keeps its
  own cursor (`ngit_cursors`, stream `prs_reconcile`) so a gap longer than the window is still
  covered, and it never moves `prs`. A relay that is slow or refuses the read costs the pass a
  report line (`sweep: …`), not its news.

## PR previews

A repository with an `ngit.previews` entry also gets a preview environment for its open,
trusted PRs: a named build command and static output directory, built on a disposable
`git archive` snapshot of the PR tip inside a bubblewrap sandbox (submodule contents are
resolved into the snapshot), served at the stable `<public_url>/p/<pr>/<token>/`, linked on
the PR's kanban card, and — once per PR — as a kind-1111 comment on the PR itself. A build
with no non-empty `index.html` fails loudly instead of reporting `ready`. Revisions rebuild
in place at the same URL; a failed build clears its output and posts the log tail without
advertising a URL (card only, never a PR comment); closes and merges remove the preview and
the link 404s while the PR comment stays; old previews expire after `retention_hours`. The
pass builds at most `builds_per_pass` previews per repository per run (the rest stay due for
the next pass), and reports them under `previews` in `hng ngit sync --json`.

Previews follow the same author gate as review cards (a trusted author or maintainer, a
trusted `review-required` label, or `hng ngit answer --yes`); a held stranger's PR builds
nothing. `hng preview build|inspect|clean|list` and `hng preview serve` are the manual side.
The full configuration, isolation rules, URL/access design and deployment unit are in
[`previews.md`](previews.md).

### Auditing: every open root has a row

A pass only reads what arrived after its cursor, so a PR it passed over used to leave no
evidence anywhere: a client showed it open, the board had no card, and the only signal was
somebody noticing it by eye. `hng ngit audit` is that check as a command:

```sh
hng ngit audit --channel concord:<community-id>:<channel-id>   # one mapping
hng ngit audit --all                                           # every mapped channel
hng ngit audit --channel ... --json                            # one object, or a list for --all
```

It reads every proposal the relays will serve (`--since 0` by default) and the applied/closed
statuses that make one not open, then asks `ngit_links` about each open root. Each root is
printed with one of four marks:

| mark | meaning |
|---|---|
| `linked` | a row the pass owns: a card, a queued notice, a held question |
| `folded` | a `skipped: folded onto <root>` row: the same work as that root |
| `skipped` | any other `skipped:` row, with its own reason |
| `UNLINKED` | no row at all — the bug this exists to find |

It is read-only and exits 1 when anything is `UNLINKED` (or a relay read failed), so it fits a
cron line or a release check. A root whose row already says `merged`/`closed` is not open and is
not listed, even where a relay has aged the status event out of its history.

A skip is a record, not a lifecycle: `skipped: <reason>` in `ngit_links.state` says the pass
read the proposal and deliberately made no card of its own, and `detail` carries the
machine-readable form. Every walk that owns a *root's* card ignores these rows — guards,
labels, verdicts, fixes, stale reviews — because the alias has no card, label or review of its
own. The merge route is the exception: `ngit merge-check <folded id>` follows `folded_into` to
the root's row, so merging the alias checks the card the work is actually sitting on.

A fold lasts only while its root is open: when the root's row is `closed`, the pass releases
the alias — the row becomes a root's row (card, notice, task id) on the next pass, because a
skipped row that outlived a close is a proposal nothing would ever read. The alias has to be
live too: a close, or an applied answer, that the same pass carries for the alias itself
leaves the fold alone, and a release whose `ready` line already went out is written
`signalled` rather than `pending` — a row that promises a delivery the queue does not hold is
stranded in the other direction.

## The verdict on the PR

A reviewer's verdict is one comment on the review card, and the pass publishes it where a
reader of the PR will find it: the same text, as a NIP-22 kind-1111 comment on the PR root,
signed by the review identity. Nothing is summarised — `ngit pr view <id> --comments` shows
the wording the reviewer wrote, which is what the label pass derives the PR's label from and
what `scripts/merge_pr.sh` reads before it merges. One verdict, one place, two readers.

The one thing the pass adds is the revision the verdict is about. A review is a statement
about a commit, and the merge route has to know which one it was, so the published comment
carries a `Tip: <sha>` line: the reviewer's own when they wrote one, otherwise the tip the
pass knows for the comment (the tip the review card was issued for). It is added rather than
inferred later because nothing else records what the reviewer read — a `created_at` can say
*when* a comment was written but not *what* it saw. A verdict written before the current tip
event is published **without** a marker, deliberately: it is about an earlier commit, and
claiming otherwise is exactly the lie the merge guard exists to catch.

The event's shape is the one ngit 3.0.5 publishes: root `E`/`K`/`P` naming the PR, its kind
(`1618`) and its author, and parent `e`/`k`/`p` naming the PR itself for a top-level comment —
no `a` tag, which is why every reader matches it by its root `E`. `ngit.review_secret_file` is
the review role's key; the pass refuses to publish with the gateway's own key, because a
verdict signed by the identity that authored the PR is a self-review, and the merge route will
not accept it as a second signature.

Three properties the pass keeps:

- **Once per card, not once per poll.** The link row remembers which comment of which card was
  published as which event, so a quiet poll publishes nothing. The event's `created_at` is the
  comment's own timestamp, so a retry signs the identical event id rather than a second
  comment — and a verdict the reviewer already published by hand is recognised by its text and
  key and left alone, as long as it is at least as new as the tip it has to cover. (A
  hand-published comment that names no `Tip:` is published once more with the marker added:
  the words are already on the thread, but an approval the merge route cannot match to a
  revision is not one it can act on.) When the hand comment is the newer of the two, it is the
  one `newest_verdict` reads, and the merge still refuses it until it names a tip the branch
  carries: the refusal is correct, and the answer is a review of the tip that is there. The
  label is the signer's to set; the bridge does not invent one for a verdict it did not sign.
- **Read back before it is recorded.** A relay's OK is not the thread: the pass fetches the
  PR's comments again and records the verdict only when the event is on the PR. A failure is
  reported as an error and retried on the next poll; it never holds the cursor.
- **One line in the channel.** `review <pr nevent> -> approved|changes-requested (task <id>)`
  is queued through the same outbox as every other notice, so it is delivered once and a busy
  daemon is a delay rather than a loss.

`ngit.verdicts: false` turns the publication off; with no `review_secret_file` the pass
publishes nothing and says so in its report — a deployment that has not adopted the review bot
is quiet, not broken.

**A card finished before the tip moved is re-queued.** A revision re-opens the card for the new
tip, but the row records the tip whether or not the re-open happened: a move read by a version
without that transition, or by a pass that found the card in a state it would not touch, leaves
the PR with a verdict for an older commit and no reviewer looking at the new one — the same
silence as a dropped revision, and invisible in every count. So each pass also asks the board
the question the revision asks: a PR still open, whose link records a tip newer than its card's
completion, gets that card back in the queue (`healed` in the report) with the review brief and
a comment naming the move. It is the comparison, not the event, that is remembered, so the heal
is a no-op once the card is queued and cannot loop.

## The label on the PR

`ngit pr list` has a LABELS column, and it is where a reader looks before opening anything.
Two writers keep it current in one namespace: two columns on a PR, and the bridge's third on
an issue.

| label | who signs it | when |
| --- | --- | --- |
| `review-required` | the bridge (the gateway's key) | no verdict yet — what a new PR gets |
| `stale` | the bridge | a verdict exists, and it does not cover the tip the PR carries |
| `reviewing` | the reviewer (the same key as the verdict comment) | a review card is claimed and running: the reviewer is reading this tip |
| `changes-requested` | the reviewer | the newest verdict asks for changes |
| `approved` | the reviewer | the newest verdict approves that revision; merging is still the operator's |
| `in-progress` | the bridge | an issue's card is claimed and running, and its claim lease is live |
| `blocked` | the bridge | an issue's card is waiting on a person |

The reviewer's column is one word wide: `reviewing` is the claim on a review, and the verdict
that ends it replaces it — the same key publishes both, so the same retraction removes the
previous word (a re-review's `reviewing` replaces the last verdict label the same way). A claim
that ends without a verdict is retracted and nothing replaces it: the card was abandoned, or
its claim lease ran out, and the verdict label the reviewer published earlier is a fact about
the revision it reviewed rather than a statement about this one. A verdict that covers the tip
the PR carries always wins over the claim: the comment is the record, and the pass publishes
the word it states.

`stale` is not `review-required`: the first says an approval was given and no longer covers the
head, the second says nobody has approved anything yet. They were one word while one writer
published both; a reviewer's old `approved` cannot be retracted by the bridge's key, so the two
sit together as a legible history rather than an argument.

**The reviewer publishes both artefacts, and the bridge only reads the verdict labels.** The
reviewer's publisher signs the kind-1111 comment and the kind-1985 label in one act, with the
review identity's key (see "The verdict on the PR"). The label's content carries the same
`Tip: <sha>` line as the comment, so the public word is checkable on its own. The bridge never
signs `approved` or `changes-requested`: a verdict it published would be the implementer's
identity approving the work it is meant to check. What the bridge does is read the label with
its signer, report a disagreement between the newest verdict and the newest label, and — when
the comment landed and the label did not — ask the review publisher to finish the missing half.

**The bridge keeps the queue words.** `review-required` on a new proposal or a revision, and
`stale` when an approval no longer covers the head, are statements about the queue rather than
about the code, so the gateway's key signs them. Each writer reconciles only its own events:
NIP-09 deletion is effective for its own key, and a maintainer's label is sticky. The bridge
retracts a duplicate queue word or a legacy verdict label it signed itself; it leaves every
other key's event alone, including a reviewer's superseded `approved`.

**The verdict is read from the PR root, not from the board.** The bridge publishes the review
card's verdict as a NIP-22 kind-1111 comment on the PR (root `E` = the PR, signed by the review
identity — see "The verdict on the PR"), and the label pass reads the newest verdict off the PR
root. The newest verdict wins — **from a configured reviewer**. The `reviewers` list (or the
review key it is derived from) is applied in the relay read and again on the parsed comment; an
empty list means no verdict is in force, and no card is finished or re-queued by one. The card
is the queue and the PR is the record: a reader of the label can fetch the comment it was
derived from, and a verdict nobody published leaves the label where it was rather than
publishing a state the PR itself does not carry.

**The same read finishes the card.** The verdict a label is derived from is the review's end,
so the pass applies it to the PR's card in the same step: `approved` completes the card with
the verdict as its result (the merge stays the operator's, and the `approved` label is the
public half), and `changes-requested` opens the fix card the verdict asks for — one card per
verdict event, with the findings, on the implementer's desk — while the review card stays
parked on the verdict until a revision reopens it. One rule decides both — a verdict covers
the tip it was given for — so a revision that moves the tip leaves the label at `stale` (or
`review-required`, if nothing was approved) and the card untouched until a reviewer reads the
new tip. Only a card the bridge parked, or one in the `review` lane, is acted on: a card
blocked on a person's question is never finished or re-queued by a verdict, however green it
is.

**One pass corrects each writer's own leftovers.** The label pass walks `ngit_links`, reads
each open PR's verdict and the label events the PR carries off the same relay set it publishes
to, and decides the queue word that belongs there. It publishes that word with the gateway's
key and retracts every other live event **by that key** — including a second event carrying
the same value (two publishes racing; a test by value cannot see the pair) and a verdict word
an earlier version of the bridge signed. The survivor is chosen first — the row's own event
when the relays still serve it, otherwise the newest live one — and the rest are retracted. A
row that says the label is there is not evidence the relays still hold it: when no live event
carries the word, the pass publishes it again. A merge leaves the last verdict in place: it is
the verdict the merge was decided on.

**The label and the merge guard ask the same question with the same list.** Both accept a
verdict only from a key the verdict allowlist names, and both read the label's signer as well
as the comment's. What they do with the answer differs by one step, and the gap is deliberate:
the label reports the verdict (`approved`) as soon as a permitted reviewer says so, while
`scripts/merge_pr.sh` additionally requires that the verdict covers the tip the merge would
land — a comment by its `Tip:` line, a label by its own `Tip:` line or by being newer than the
event that named the current head. So a PR approved at an earlier revision reads `stale` on
the column and is still refused a merge (exit 9) until somebody reviews the tip that is there
now; a stranger's or the author's own verdict moves neither. The label is the state, the guard
is the safety, and the guard is the authority when the two disagree.

**A verdict that cannot be read does not fall back.** If the newest comment states a verdict in
words the bridge does not recognise, the label is left untouched and the pass records the event
id and the relay: publishing an older approval over a verdict nobody parsed is the wrong
direction. The same holds when the relay read itself fails, or a PR the pass already labelled
has no verdict it can read any more — the row keeps what readers see and the next poll tries
again.

**Relays can disagree.** The read is per relay, so two relays holding different newest verdicts
(one of them missed an event) is visible: the newest `created_at` wins, the pass records which
relay's verdict it used, and a note names the relays that saw something else.

Two things about the format were measured against ngit 3.0.5 and decide how it is published:

- The namespace is `#t` (NIP-32), because that is the label a `ngit pr list` reader shows; a
  namespace of the bridge's own does not appear in the column at all. One kind-1985 event
  carries `L=#t`, `l=<label>,#t`, the repository's `a` and the PR's `e`.
- A later label does **not** supersede an earlier one: ngit merges `#t` labels, so publishing
  `approved` over `review-required` shows both. Each writer therefore retracts the event it is
  replacing with a NIP-09 kind-5, sent to every relay it published to — and only its own. The
  reviewer's new verdict label replaces the reviewer's previous one; the bridge's queue word
  replaces the bridge's previous one. Without the retraction the column accumulates a history,
  and a superseded `approved` still reads as a green light.

A PR with no verdict and no review card carries **no label at all** (reviews turned off, or a
card that could not be made): nothing says a review is coming, and a label would be the bridge
inventing one. The bridge retracts its own labels on such a PR; another key's event is left to
its signer.

A reader with a cached checkout may still show the previous label until ngit refreshes its
`.git/nostr-cache.lmdb`: the events on the relays are the state, and the cache is a copy of
them. `ngit.labels: false` turns the whole thing off — a deployment that does not want the
extra events on its repository's relays publishes none.

Retrofitting is deliberately not done: the first poll after upgrading labels the PRs it
carries, and an old PR still open is labelled when a revision puts it back in the window.
Publishing a label onto every PR the bridge ever announced would be a burst of events nobody
asked for, and a merge is left as it is — its link is closed, and the label a merged PR
carries is whatever it was decided on.

### A verdict the pass has already gone past

The pass reads a verdict only for a PR the poll carried (or one its row already labels), so a
verdict that arrived while the bridge was down — or before it applied verdicts to cards at all —
sits behind the cursor and is never read again. A card parked on such a verdict is then
unhealable by any later pass, and so is every later fix to this path: the cards a fix is
written for are exactly the ones the pass will never see.

`hng ngit reconcile --channel <id>` is that heal, run on demand:

- It walks the PR links whose card is `blocked` with the bridge's own `Verdict:` hand-off, reads
  each PR root's newest verdict again, and applies the rule above: `approved` completes the card
  with the verdict as its result, `changes-requested` queues the fix card its verdict asks for
  (and says so once when that card already exists), and a verdict a newer tip has superseded puts
  the card back in the review queue for the tip the PR carries — the transition a revision writes.
  Finishing a card on a superseded verdict, or re-requesting a fix the implementer already pushed,
  would both be wrong.
- A card blocked on a person's question matches no marker: it is not listed by `--dry-run` and
  not moved by the real run. A closed or applied PR is skipped for the same reason it is final.
- `--dry-run` prints one row per card — `<card>  PR <short>  blocked -> <status> (<profile>):
  why` (a changes request reads `blocked -> fix card (<profile>)`) — and writes nothing: no
  status, no comment, no link note. The blast radius is read
  before it lands.
- It is idempotent by construction: an approval leaves `done`, a superseded verdict leaves
  `ready`, and neither is a candidate next time; a changes request leaves the card parked on the
  verdict, so its fix card's key is what makes the second run a no-op and a note.
- The label is not this pass's to write. It applies the card, records the verdict anchor on the
  link, and the next `ngit sync` publishes the label that verdict earns.

## The word on an issue

An issue carries the bridge's word while its card is doing something, derived from the card row
on every pass and never from the issue's text:

| label | the card row says | who signs it |
| --- | --- | --- |
| `in-progress` | `running`, and the claim lease (`claim_expires`) is in the future | the bridge (the gateway's key) |
| `blocked` | `blocked` — waiting on a person's question or decision | the bridge |
| *(no label)* | queued (`ready`/`todo`), parked (`review`), `done`/`archived`, no card, or a `running` row whose lease has run out | — |

The bridge's key signs both words, and it reconciles only its own: a maintainer's `ready` (the
gate that queued the card) lives in their column and is never retracted by this pass. The read
is one `issue_labels` call for every linked issue per pass, and the link row records the word
last published (`label`, `label_events`, `label_pending` on the issue's own detail) so a quiet
poll writes nothing. When the row changes, the old word is retracted with NIP-09 in the same
publish that writes the new one; when the card ends or is deleted, the word is retracted and
nothing replaces it.

**It never gates anything.** The ready label is the only issue label that authorises work, and
it is a maintainer's; `in-progress` and `blocked` are for a reader who does not open the board,
so they are derived from the card and corrected whenever the card disagrees with them. A
crashed worker's claim expires on the board, and a row still saying `running` with a lease in
the past publishes (or keeps) nothing: the next pass retracts the stale word. A manager who
wants the word gone before the lease runs out moves the card; the label follows it.

## Bot identities and profiles

A bot role is a job with its own voice: it gets its own key and, when it runs agent work, its
own Hermes profile. The default profile stays the box's general-purpose agent and is never a
bot's signature.

- **deps** — dependency proposals. The role's identity signs the `pr/deps-*` branches and the
  CI triggers; the scheduled unit that scans, builds and pushes holds it, so the role needs no
  profile of its own. The pipeline is `hng deps run`, configured from the gateway's `deps:`
  block and kept as its own oneshot (see `docs/deps.md`) — never a pass in the daemon's poll
  loop.
- **review** — PR verdicts. It has both: an identity to sign with and a profile the bridge
  dispatches its tasks to (`ngit.review_assignee: review`). The profile is what makes a review
  cheap or careful — its model is set once, and there is no per-task or per-config model to
  keep in step with it.

Rules that keep the pairing honest:

- **The key belongs to the role, not the host.** Keep it outside every checkout at mode `0600`
  and hand it to a command by path (`--nsec-file <path>`), never as an argument value, never
  into a log, never into a tracked file. A role that borrows the default profile's key is not
  a role: its work becomes unattributable.
- **The verdict goes on the PR.** The bridge publishes the review card's verdict as a NIP-34
  comment signed as the review role's own identity, from `ngit.review_secret_file` (see "The
  verdict on the PR"). The manual route is for a card that is gone, or a review that predates
  the bridge -- not a second publisher. A reviewer that publishes by hand *and* leaves a verdict
  on the card puts two kind-1111 comments on the PR: the bridge treats an existing comment as its
  own only when the text is byte-identical, and a card comment that carries readback notes or a
  gates summary never is. One review, one comment: write it on the card and let the bridge
  publish it.

  ```bash
  ngit pr comment <id|nevent> --body "<verdict>" --nsec-file <path to the review key>
  ```

  The command reports a signed event, not a relay's acceptance: read the thread back **from a
  relay** before calling the verdict published. Read it by the kind the command actually
  published: `ngit pr comment` publishes a NIP-22 `kind: 1111` whose uppercase root tags
  (`E`/`K`/`P`) name the PR, and whose lowercase parent tags (`e`/`k`/`p`) name it too for a
  top-level comment — `--reply-to` points the parent tags at the answered comment, so it is the
  root `E` that always names the PR. A `kind: 1622` filter returns nothing and reads exactly
  like a comment no relay kept: no ngit release ever wrote 1622 (comment publishing arrived in
  2.3.0 and was NIP-22 from the start), and the 1622s in this repository's history were
  hand-published by the bots. Query the author and the kind, then match the root tag to the PR
  (`nak req -k 1111 -a <bot npub> <repository relay>`); a comment that only exists in the local
  view is not on the PR, and a relay that does not know the identity yet is the usual reason.

- **The profile must exist before the config names it.** `review_assignee: review` on a host
  with no `review` profile files a task that nothing will pick up. Create the profile first,
  then point the bridge at it.
- **A new identity is an operator step at the relay.** A GRASP may gate writes by author
  (`NGIT_REPOSITORY_WHITELIST`), and whether a comment needs the identity listed depends on the
  deployment — check by publishing and reading the answer back, never by trusting the publish
  command's success line. Adding the bot's npub to that list is a deployment change: the bridge
  does not make it, and a bot must not add itself. Until the operator does, say which relay
  refused and why, and report the verdict on the task with the refusal quoted.

## Delivery: decide, queue, then record

A poll decides what the channel should hear, writes each notice into `ngit_outbox`, and only
then hands it to the daemon. The record moves when the daemon says it took the message, not
before:

- **A busy daemon is a delay.** A running turn holds the daemon past the 20s socket timeout.
  That is `NotifyBusy`, not an error: the notice stays queued, the pass reports it as `pending`
  and exits 0, and the next pass delivers it. A refusal — no channel, no keys — is an error,
  because the next pass would hear the same thing; the notice still stays queued, so fixing the
  cause delivers it.
- **One timeout per pass.** The drain stops at the first notice the daemon did not take: it has
  already ignored one for the whole timeout, so the rest wait rather than each costing another.
- **A retry cannot double-post.** Every queued notice has its own idempotency key — the queue
  row's id, sent as the `send` op's `id`. The daemon records the key against the message it
  published, so a notice that landed but lost its acknowledgement is answered with that message
  rather than posted again. The same mechanism covers the issue notice and the question, which
  is why `held` (not `asked`) is the state until the question is delivered.
- **A merge supersedes an unsent review line.** If the PR merged before its review message went
  out, the queued line is replaced: the channel is not told a PR is ready for review after it
  has merged, and nothing that landed is hidden.
- **The cursor follows the queue, not the daemon.** It advances past an event whose notice is
  queued — the queue is durable — and stops short of one that was only deferred. A poll that
  reads nothing new still delivers what the queue holds: delivery does not depend on the relay
  window.
- **A reset starts from now.** If `ngit_cursors` loses a repo's cursor it was deleted by hand,
  and reading from `lookback_hours` would replay a week of PRs into the channel in bursts. The
  bridge starts from `now` (minus the 5-minute overlap) instead. A repo it has never read keeps
  the configured floor.
- `max_prs` bounds how many PRs one poll announces (message *and* task). The first run, or a
  catch-up after a long outage, must not dump a month of merges into a channel; the
  remainder is counted as deferred and picked up on later polls. The cursor only advances
  when a poll left nothing deferred, undelivered or without its task, so a backlog cannot be
  stepped over.

Messages go through the daemon's existing `send` op, so they are published as the gateway's
identity with the same signing, NIP-42 and recording as any other reply. There is no second
transport. Every notice names the issue or PR it is about by an `nevent` — never only a bare
hex id — so a Nostr client renders the referenced event as its own artifact instead of showing
the id as text.

## State and recovery

In the gateway store (`store.py`):

- `ngit_links` — `(repo, kind, source event id) -> task id, board, state, note`. States:
  `ready`, `held`, `asked`, `authorised`, `declined`, `deleted` for issues; `pending`,
  `signalled`, `merged`, `closed` for PRs. `pending` means the notice is not confirmed; `asked`
  is written only once the question reached the channel. One prefix is a record rather than a
  lifecycle: `skipped: <reason>` says the pass read this proposal and deliberately made no card
  of its own — today `skipped: folded onto <root>` for a re-push published as a second 1618,
  with `detail.folded_into` naming the root in full. A skipped row never advances, and every
  walk that owns a root's card ignores it; the one exception is the release that unfreezes a
  fold whose root was closed, which rewrites the row as a root's own. `hng ngit audit` lists it
  as `folded` (or `skipped`), never as `linked`.
  A PR has **one row per proposal**: the root carries the card, and a folded re-push gets its
  own row saying which root it repeats. The `note` keeps the PR's
  nevent, subject, author, branches, the tip an event last named (`tip`, `tip_at`) and the
  merge commit once a status event names one, so a later poll can act on news whose event it
  no longer carries.
- `ngit_comments` — which comment has been copied onto which task.
- `ngit_cursors` — the last event time each repo's PR poll reached, with a 5-minute overlap so
  clock skew cannot skip an event; the link table, not the cursor, prevents a duplicate.
- **A missed status event heals on the next pass.** The cursor is a watermark on what a poll
  *reached*, not proof that every event before it was delivered: a kind-1631/1632 that reaches
  a relay after the poll whose window covered its timestamp sits behind the cursor. The
  trailing sweep (above) re-reads the two status kinds over `ngit.sweep_hours` every pass, so
  the next one closes the link and completes or blocks the card. The manual repair —
  `hng ngit sync --channel <id> --since <epoch just before the event>` (with `--dry-run` first:
  it reports `would close`/`would merge` and writes nothing) — is only for an event **older
  than the window**, or for when the sweep is turned off.
- `ngit_outbox` — one row per notice (`issue`, `question`, `ready`, `merged`), `queued` until the
  daemon took it and `sent` after, with an attempt count and the last error.
- `send_keys` — the daemon's receipts: which idempotency key produced which message.

Recovery:

- **A task deleted by hand** keeps its `deleted` link. The next sync reports it and does not
  recreate it. `--recreate` creates a new task and updates the link.
- **The daemon was busy or down** when a notice was due: the notice is queued, the report says
  how many are waiting, and the next pass delivers them in order. Nothing was lost and nothing
  was asked twice.
- **A `pending` PR with no notice in the queue** — a pass that died between writing the link and
  queueing the notice — is noticed on the next pass: the notice is made again from the link's own
  note (subject, author, branch, nevent) and the report says so. Without that, the cursor having
  moved past the PR would leave it stuck.
- **A row still `pending` after a whole pass** is counted, once, in the pass output:
  `stale: N link row(s) were already pending when this pass began and still are (oldest …)`.
  Those rows were waiting when the pass started and are still waiting when it ends, so either
  the card they promised was never made or their notice cannot be delivered; the same line
  names how many have no queued notice at all. A pass that only counts what this tick queued
  reports a stuck queue as a quiet one.
- **A relay read fails**: PRs are reported as an error and issues still import; the queue is
  still drained, so a notice already decided on is not held back by the relay.
- **A verdict is behind the cursor** — it arrived during downtime, or before the bridge applied
  verdicts — so no ordinary pass will ever read it again: `hng ngit reconcile --channel <id>`
  (with `--dry-run` first) applies it to the card parked on it, and a second run is a no-op.
- **Catch-up after downtime**: the cursor is where the last successful poll ended, so the next
  poll reads the gap; events already linked are not reported again, and notices already queued
  are delivered from the queue.

## Not in this bridge

- Publishing status events from the board back to Nostr (a task completing does not close or
  apply the issue). The mapping is one-way for status on purpose: the board's lifecycle is the
  board's, and a status event is a public statement someone should choose.
- Merging. A review card ends with a verdict — published on the PR and on the card — and the
  merge is the operator's (`scripts/merge_pr.sh`, which refuses it without an approved verdict
  from a permitted reviewer covering the tip the merge would land); the bridge only watches for
  the status event a merge produces.
- Retrofitting review tasks for PRs announced before this bridge made them. A PR already
  `signalled` with no task stays that way: the channel was told what happened at the time, and
  a change of behaviour is not a reason to rewrite it.
- PR revisions are handled as events only (kind 1619, or a republished proposal carrying its
  tags): a branch that moved without publishing one changes nothing. Drafts (1633) are not
  read, and the channel gets one signal per PR and one per merge — a revision reopens the
  card, it does not post.
- Any per-issue visibility rule. A private repository keeps everything derived from it private;
  the bridge carries no second set of rules.
