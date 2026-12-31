# Hermes Nostr Gateway

A Nostr hub for Hermes agents in three parts: comms on every Nostr surface, the ngit-kanban
workflow that turns a repository into cards and merges, and the bot helpers that work that queue.

## Three pillars

**Comms.** Every Nostr surface — DMs, public mentions, Concord communities, Marmot groups, Iris
Chat conversations — arrives on one local socket as one event stream, and one policy decides
what is worth waking an agent for. A message is live: it is decided one at a time, and a failure
touches only that message.

**The ngit-kanban workflow.** A channel's NIP-34 repository is read to a cursor and reconciled
into that channel's board and notices: an issue becomes a task, a PR becomes a review card, a
verdict opens a fix card or finishes it, a merge closes it. **The card is the queue, the PR is
the record.** It is batch work: a pass stops at the event it could not deal with, and the next
pass carries on from the cursor.

**Bot helpers.** Two roles with identities of their own work that queue: the **review bot**
writes the verdict on a PR's review card (the ngit pass publishes it on the PR as a signed
kind-1111 comment) and the **Deps Bot** scans the repositories daily and pushes one `pr/deps-*`
proposal per vulnerable package, each with its review card. Neither merges — the merge is the
operator's. See "Bots and roles".

All three run on one spine: the same `identity`, the same `relays`, the same `control` pane and
the same `concord.projects` mapping — channel → checkout → project → board. What the workflow
does not share is the message policy: an issue is not a message, so nothing scores its reach or
authority, and whether an issue author's work is queued is `control.trusted_npubs`, not a verdict
on a message. The invariants that keep the live planes and the batch passes apart are recorded in
[`docs/decisions.md`](docs/decisions.md#the-gateway-is-a-bridge-as-well-as-a-pump).

## Planes

Hermes has no Nostr platform of its own. This gives it one without pretending Nostr is a single
protocol: a NIP-17 DM, a legacy NIP-04 DM, a Concord channel message, a Marmot group post and an
Iris Chat conversation all become the same `message` frame, carrying the same sender,
conversation, reach and authority fields.

| plane | carries |
|---|---|
| `nip17` | DMs: 1059 giftwrap → 13 seal → 14 rumor, with reactions and NIP-92 media |
| `nip04` | legacy DMs (kind 4) |
| `nip01` | kind-1 mentions and NIP-22 (1111) comments on our threads, answered in public; the authors and keywords in `feeds` |
| `concord` | serverless end-to-end encrypted communities: invites, channels, reactions |
| `marmot` | MLS groups, proxied to `wn-agent`'s control socket |
| `iris` | Iris Chat private chats (Nostr Double Ratchet), proxied to the `iris` CLI |

A digest batch arrives as an ordinary `message` frame on plane `digest`.

Under them:

- **One daemon per identity.** `hng serve` holds the socket and one subscription per relay.
- **One socket.** NDJSON over a 0600 Unix socket, no network listener. A connection is checked
  with `SO_PEERCRED`, so it answers only the uid the daemon runs as.
- **One policy.** Reach (`immediate`, `digest(<interval>)`, `drop`) and authority
  (`instructions`, `none`) are decided per message from sender, plane and kind — in one place,
  not per transport. The two are independent: a correspondent a rule names can reach the agent
  and still not instruct it, and a stranger reaches neither — the shipped config's first rule
  refuses `group: unknown` above every wildcard, with `defaults: drop` beneath it.
- **One adapter.** `integrations/hermes-plugin/` is the Hermes platform plugin. It maps frames
  onto Hermes' platform contract and `authority` onto `source.role_authorized`, and it owns the
  outbound replay guard, so a reply Hermes redelivers is not published twice.
- **A room turn is not answered blind.** When a channel frame is already a turn, the adapter
  asks the daemon for that conversation's rows ending just before the trigger and hands them to
  Hermes as `channel_context` — user-role context, never a second trigger, and never a change to
  what triggers. DMs get none. The window is the adapter's (`channel_context`: 20 messages /
  8000 characters / 2 hours by default), so its cost is a per-deployment choice; the daemon only
  honours the count, and a daemon too old to scope the page degrades to no context with one
  warning rather than to another room's lines.
- **Durability.** A message is stored before it is delivered, replayed if the adapter never
  acknowledged it, and retried per relay by republishing the same signed event — never a re-wrap,
  which would change its id and show the peer a duplicate. A reconnect batch is shaped: only the
  newest message per plane and conversation is a turn, and older ones are acked as context
  (`superseded`) so a burst written into a dead stream costs one turn, not six.
- **Coverage that is measured.** Reads span `relays.read` plus the kind-10050 inbox relays of
  every peer in `groups`; per-relay counts and last errors are in `hng status`, because "we read
  all relays" is a claim a status line should be able to prove.

### The socket

Ops in: `subscribe`, `ack`, `mark_read`, `send`, `status`, `health`, `history`, `drops`, `peers`,
`media.get`, `marmot.group`, `marmot.timeline`, `replay.skip`, `ping`. `history` is either the
store's newest rows, or — with `conversation` + `before_at` + `before_id` — one conversation's
page ending strictly before that anchor, oldest first; a scoped reply echoes the request
(`scoped`, `conversation`, `before_at`, `before_id`) so a client can tell it from an older
daemon's unscoped answer.

Frames out: `message`, `blocked`, `delivery`, `reaction`, `concord_invite`, `media`, plus a reply
envelope per op (`subscribed`, `status`, `health`, `history`, `drops`, `peers`, `ok`, `pong`,
`error`). A `blocked` frame carries a `reason` (`rate_limited`, `not_allowlisted`, `digest_quota`,
`route_key_missing`, `route_unresolved`) and never looks like chat. It also carries `final`, the
row's fate rather than the reason's: `true` when the row is retired (a policy refusal, never
replayed) and `false` while the daemon is still offering it, so a consumer settles a finished
refusal and holds a replayable one instead of guessing from the reason string. A replayed
`message` carries `replay: true`; one that a newer message in the same conversation has made
context also carries `superseded: true` (with `superseded_by` naming the newer row), and the
adapter acks it without a turn.

### The slash menu a client can see (`advertise`)

Hermes dispatches any `/command` it receives on this platform, but a client renders a menu only
from a bot's **kind-10304** manifest — and only for a conversation member whose **kind 0** says
`bot: true`. Both are published by this daemon when `advertise.publish` is configured; neither
changes the wire: selecting a command sends `/name args` as ordinary text.

The catalogue is the host's own, not a list kept here. The Hermes plugin writes
`hermes_cli.commands_platforms._gateway_available_commands()` (plus plugin commands) to
`commands.json` beside the socket at startup, and the daemon drops what this plane cannot render
(`/topic`, `/voice`, `/save`), ranks the rest, and caps it at the client's 64. Publishing is
skipped when the stored content hash matches, and every publish is *read back* per relay: a
receipt is not retention.

A relay that answers with a rate limit or an outage is owed the copy, not refused it: the attempt
is remembered with a backoff (a minute, doubling, six attempts) and retried when it is due, and
`hng profile show` says when that is. `hng status` also reports the catalogue the plugin wrote and,
when its last write failed, why — a renamed private Hermes import must not empty the menu silently.

```
hng profile show                 # what would be advertised, and what was last published
hng profile publish              # publish what differs, then report each relay's answer
hng profile publish --only commands --force
```

`publish: [commands]` advertises the menu without touching the identity's kind 0, for a
deployment where another process owns that profile.

### Holding a message back, or steering it: `/queue` `/q` and `/steer` `/s`

A message that lands while the agent is mid-turn arrives as another instruction, which is either
an interruption or a line lost among the backlog. Two prefixes let the sender choose, each with a
short spelling:

- **`/queue <text>`, `/q <text>`** — hold it until the current turn ends, then run it as its own
  turn. "I am not interrupting you; do this next."
- **`/steer <text>`, `/s <text>`** — steer it into the turn that is already running, as guidance
  rather than a new request. "Change what you are doing now."

The words are Hermes' own, and so are the short forms: an agent and a person should not have to
learn two vocabularies for the same idea. The aliases are only spellings — `/q` is `/queue`, `/s`
is `/steer` — so they resolve to the same mode and take the same gate: one implementation of each
behaviour, and the record says what the sender asked for rather than which word they typed.
`/guide` was this gateway's own coinage for steering and is retired; it is still accepted as a
deprecated alias of `/steer` for a release, so an old message is not silently treated as text.
There is no `/g` — the short form is `/s`.

"Current" is per conversation, because that is what a Hermes session is: a `/queue` from one room
cannot hold a message behind another room's turn.

Both prefixes are read in the daemon, after the policy has decided the sender's reach and
authority and before the frame is built. Only a sender the policy gives **`authority:
instructions` and `reach: immediate`** can use them: anyone else's prefix is stored exactly as
typed and reaches the agent as data, because a stranger must not be able to queue work or steer a
turn by typing a word.

## The ngit-kanban workflow

`hng ngit sync --channel <conversation>` reads a channel's NIP-34 repository to a cursor and
reconciles what it finds into that channel's board and that channel; the conversation is the
only address a pass needs, because `concord.projects` supplies the checkout and the board:

| event | becomes |
|---|---|
| kind-1621 issue | a task on the channel's board, once a trusted npub labels it `ready` |
| kind-1111 comment | a comment on that task, in `created_at` order, once |
| kind-1111 @mention | one reply task, naming the thread and the command that answers in it |
| kind-1618 PR | one notice in the channel, and one review task on the board (held for a question if its author is neither trusted nor a maintainer) |
| kind-1631 applied | a `merged as <commit>` follow-up; it completes the review task |

An issue is queued when a trusted npub (`control.trusted_npubs`, or the concord plane's own list)
publishes the `ready` label on it (`ngit.ready_label`). Until then it is recorded as waiting — no
task, no worker — and the channel gets one line saying so. A mention of the gateway's own npub in
an issue or PR comment becomes a reply task, because being named is the one request in a repo
aimed at the bot. `ready_label: ""` restores the older rule (a trusted author's issue is created
`ready` on sight; anyone else's is `blocked` and asked about, answered with
`hng ngit answer <task-id|nevent> --yes|--no --by <npub>`).

A verdict the pass has already gone past — one that arrived while the pass was down, or before
the pass applied verdicts to cards — is read again by `hng ngit reconcile --channel
<conversation>`, which applies it to the card parked on it: `approved` finishes the card,
`changes-requested` queues the fix card its verdict asks for. `--dry-run` names every card and the
transition first, and a second run moves nothing.

A re-push published as a second proposal is folded onto the PR's one root and read as a
revision, and it leaves a row saying so (`skipped: folded onto <root>`); `hng ngit audit
--channel <conversation>` lists every open PR root on the relays as `linked`, `folded`,
`skipped` or `UNLINKED`, and exits 1 on the last — the check that turned "wrong by eye" into a
command.

The join outwards is published too. A card that came from an issue produces a comment on the
issue naming the proposal, and one on the proposal naming the issue, as soon as the proposal is
published (`scripts/open_pr.sh push`; `hng ngit link --pr <id> --card <t_xxx>` is the same two by
hand), and the merge that resolves the issue leaves a comment there naming the proposal and the
commit. The kind-1631 is the status a client folds; the comment is the line a person reads. Both
threads are read before anything is signed, so a retry publishes only the half that is missing.

A changes-requested verdict opens a **fix card** for the implementer — the reviewer's findings
verbatim, the PR, the tip the verdict covered and the push recipe — keyed on the verdict event, so
a second round of findings is a second card and a re-read of one verdict opens none. The PR's
review card stays parked on the verdict and a revision reopens it for the fixed tip. Only the PRs
this instance speaks for are queued (`ngit.owns`, default: its own identity), and
`ngit.review_fix_assignee` picks the profile that fixes them instead of `ngit.assignee`.

A PR's review task ends in a verdict — the reviewer writes it once, on the task, and the pass
publishes it on the PR itself as a kind-1111 comment signed by the review identity, with one line
in the channel; it never merges, and the merge event closes the task. The pass chooses no model
for it: the board's default, then the assignee profile's own model, decides, and one task can be
moved with `hermes kanban set-model`. A bot host points `review_assignee` at the review role's own
profile and `ngit.review_secret_file` at its key — see "Bot identities and profiles" in
`docs/ngit-bridge.md`.

Notices are queued in `ngit_outbox` before they are sent, each with an idempotency key the daemon
records, so a busy daemon delays a notice instead of losing it and a lost acknowledgement cannot
post twice. The cursor advances past what was queued or delivered and stops short of what was
deferred, so a backlog is carried, not stepped over.

[`docs/ngit-bridge.md`](docs/ngit-bridge.md) has the configuration, the timer units and every
recovery path.

The ten-minute pass is the floor, not the whole story: `hng serve` also **watches** the mapped
repositories — a `#a` subscription for kinds 1621/1618/1619/1631, plus a `#K` one for the NIP-22
kind-1111 comments (`ngit` publishes comments without an `a` tag, so they can never match the
first filter), nothing else — and wakes
`hng ngit sync` when something changes, coalescing a channel's events for 30 seconds and running
one pass per channel at a time. It is an accelerator, never a second decision-maker: the watcher
writes no cursor, no task and no notice, and the pass still reads the repository and decides. The
timer pass stays for restarts, for relays that did not deliver and for a wake lost while the daemon
was down, so a missed event costs latency rather than correctness. `ngit.watch: false` is exactly
the scheduled-pass-only behaviour, and `hng status` shows what the watcher is doing and what it has
woken.

### PR previews

A preview is a static build of one PR tip — a Vite `dist/`, a static site — served at a capability
URL, private by default. An eligible PR is built for its current tip and rebuilt in place when a
new commit lands: the URL is `<public_url>/p/<pr-short>/<token>/` with no tip in the path, so a
revision serves new code at the same link rather than minting one an old comment could never name.
A merge or close removes the build and the link answers 404. The link is announced on the PR
itself, once, as a kind-1111 comment, and on the PR's kanban card.

The token is the gate: `access: token` (the default) puts an unguessable token in the path, and
`access: none` is only for content the operator has decided is public. Each repository's build
command, output directory, `public_url`, access mode and limits live under `ngit.previews` in
`config.yaml` — [`docs/previews.md`](docs/previews.md) has the keys, the sandbox and the server.

The CLI keeps `hng preview build <pr>`, `inspect <pr>`, `list`, `clean <pr>` and `serve` for the
same state by hand: `build` is the manual retry, `serve` the loopback static server a reverse
proxy fronts.

## Working the queue

Work arrives on the host's kanban board, and a change that lands as a PR is tracked by one card
for the life of that PR: **the card is the queue, the PR is the record**. Six rules keep the
two from becoming three state machines for one fact.

- **One card per PR root.** A re-poll, a retry, a re-push read as a second proposal and a
  revision all land on the same card; only a new PR makes a new one.
- **`done` requires applied, or an approval.** A card that reviews a PR is finished by the merge,
  or by the reviewer's approving verdict on the PR — never by a worker's word. An approved PR is
  a finished card and an unmerged PR: the merge is still the operator's. *Applied* is the status
  record or the content: `ngit pr apply` re-signs the commits, so the pass compares patch ids
  with `master` (`applied.py`) and a PR whose patches are already in finishes its card even when
  no status event names it.
- **A merge requires the card finished.** The route reads the card before it applies anything and
  refuses a PR whose card is still being worked on; `review` and `done` pass, and `blocked` passes
  only on the PR's own card.
- **Every commit carries its card.** A `commit-msg` hook writes `Card: t_xxxxxxxx` (or
  `Card: operator`), so `git log` answers which card wrote a line without the board, and the merge
  route refuses a commit that carries none.
- **Three labels, one writer.** `review-required`, `changes-requested` and `approved` are
  derived from the newest verdict on the PR and written by one pass.
- **A worker cannot merge.** A card workspace pushes its branch; `master` is the operator's.

[`docs/queue-and-prs.md`](docs/queue-and-prs.md) has what each card status means, the
transitions between them, and — rule by rule — the script, hook or CLI check that enforces it,
plus the part that is still convention.

## Bots and roles

Two jobs in the workflow are bot roles: each has its own key, separate from the gateway's
identity, and the reviewer also has its own Hermes profile. The contract — keys outside every
checkout at 0600, the profile named before the config does — is under "Bot identities and
profiles" in [`docs/ngit-bridge.md`](docs/ngit-bridge.md).

| role | what it owns | where it is configured |
|---|---|---|
| **review** | The verdict on a PR's review card: `approved` finishes the card, `changes-requested` opens a fix card; written once on the card and published on the PR as a kind-1111 comment signed by the review identity. It never merges. | `ngit.review_assignee: review`, `ngit.review_secret_file` |
| **deps** | `hng deps run` on its daily timer: scan each repository, bump the minimum for each finding at or above `min_severity`, run the repo's gates, and push one `pr/deps-<ecosystem>-<package>` proposal per vulnerable package, each with its review card. | the `deps:` block, `deploy/nostr-deps.service` and `.timer` — [`docs/deps.md`](docs/deps.md) |

Both end in the same queue the ngit workflow runs:

```
issue ──▶ card ──▶ branch ──▶ PR ──▶ review card ──▶ verdict ──▶ approved: card done (operator merges)
                                                    └──────────▶ changes-requested: fix card ──▶ PR
deps run ──▶ pr/deps-* PR ──▶ review card
```

A worker cannot merge and a reviewer only answers the card it was given; the merge is the
operator's.

## Quick start

Python 3.12+ and [`uv`](https://docs.astral.sh/uv/). One process serves one identity.

3.11 is not supported: its `asyncio.wait_for` drops a cancellation that races a completed
read, which deadlocks the adapter's replay path (the reason is in
[`docs/decisions.md`](docs/decisions.md#python-312-is-the-floor)).

```sh
uv venv .venv
uv pip install --python .venv/bin/python -r requirements.txt
uv pip install --python .venv/bin/python -e '.[dev]'
cp config.example.yaml config.yaml
$EDITOR config.yaml                     # identity.secret_file, relays, policies
.venv/bin/hng --config config.yaml status
.venv/bin/hng --config config.yaml serve
```

`hng doctor` is the one preflight, and it replaces six commands run in a remembered order: the
config parses, the identity key reads, the store is writable, the configured socket path expands
and the daemon answers, the read set is legible in one line (`N read relay(s): … ok, … refused`,
refusals counted apart from dead relays and a refused relay named as a config decision rather than
a fault), `ngit` is on `PATH` at or above its floor, the checkout the daemon runs
from has `master`'s code (HEAD is a commit that exists on `origin/master`, so a clone left on a
proposal branch fails), the live Hermes plugin copy is this build's `adapter.py` by SHA-256 (with a
warning naming the restart when the gateway process started before that copy was written), every
`concord.projects` checkout is a repository carrying a NIP-34 address, each declared project and
board exists and is bound, a timer instance or crontab line carries a pass for every channel that
queues work, and the watcher reports its state.
Every failing check names its fix; `--json` is the same shape for a script, and the exit code is 1
when anything failed. A top-level config key this build does not read is named once as an
**advisory** line (`note`) instead: a config may be set ahead of the merge that reads a block, and
residue from an older one should be visible without failing the host. Keys tolerated on purpose
keep their reason in that line (`transport`, whose `nak` publisher is deleted).

`hng skill install` copies the repository's own generic skill — `skills/nostr-gateway/SKILL.md`,
the verbs, the failure vocabulary and the traps — into `$HERMES_HOME/skills/nostr-gateway/`, so an
agent on a fresh host does not have to rediscover them. `--print` writes the same text to stdout
and `--profile <name>` installs into that profile's tree instead of the shared one.
`hng skill status` proves the copy an agent is reading is this build's — both trees, every file's
SHA-256, `--json` for a script — and exits 1 when a file differs or is missing, or when the copy
cannot be read at all, the skill's half of the question `hng adapter status` asks of the plugin
copy.

The Hermes plugin is a **hand copy**: `integrations/hermes-plugin/adapter.py` is canonical, and
Hermes loads a copy of it from its plugins directory, so a merged adapter change reaches a running
gateway only when that copy is refreshed and the process restarted. `hng adapter status` prints
both SHA-256 hashes and both mtimes and says whether `hermes-gateway` started before the live copy
was written (a stale import); it exits 1 when they differ. `hng adapter install` backs the live
copy up to `adapter.py.bak-<UTC stamp>` beside it, writes this build's file, verifies the written
bytes, and prints the restart as the operator's step — it never restarts anything. `--live` /
`NOSTR_PLUGIN_PATH` / `adapter.path` point it at a copy installed elsewhere.

Install `requirements.txt` before the editable install: it is the only path that carries the
`nostr-sdk` wheel's URL and hash. The release of the same version does not expose
`nip44_v2_conversation_key`, which Concord derives its channel keys from, so a resolver that
picks the release up by name fails only at runtime.

The daemon and the Hermes plugin have to agree on the socket path, and the daemon's `socket:`
setting is the source. Unset, it takes `$XDG_RUNTIME_DIR/hermes-nostr-gateway.sock`, or
`~/.local/state/hermes-nostr-gateway/gateway.sock` when `XDG_RUNTIME_DIR` is unset. An AF_UNIX
name is capped at 107 bytes, so on a long `$HOME` that fallback cannot bind and `hng serve` dies
at startup with a bare `AF_UNIX path too long` — `socket:` set to a short path is the fix. The
plugin reads `NOSTR_GATEWAY_SOCKET` or its `socket_path` setting, so point both at one path.

Out-of-process sends work without the gateway in the calling process: the plugin registers a
**standalone sender** that dials the same socket, so `hermes send --to nostr:<hex>` and a cron
job with `deliver=nostr` reach the daemon from any shell. The daemon still owns the identity,
relays and policy; the sender carries no second allowlist, is text-only, and drops Hermes'
control notices exactly as the live adapter does. `NOSTR_HOME_CHANNEL` is the cron home target.

A scheduled send may also address any conversation that has written to the adapter, and that set
is **kept on disk** (`$HERMES_HOME/state/nostr-adapter-peers.json`, or `NOSTR_PEERS_FILE`): a
refusal is decided once and not retried, so a memory-only set meant a cron report to a channel
nobody had posted in since the last restart was dropped with the job still reporting `ok`. Entries
older than 30 days are dropped when the file is loaded, and the file keeps the newest 500 — on a
long-running daemon a destination stays addressable until the next restart, so the rule stays
"this wrote to us", not "this may always be addressed".

The work half queues onto a **kanban board**, so the install is not finished until Hermes has the
plugin that renders it. `plugins.enabled` in `~/.hermes/config.yaml` must include `kanban`; a
`hermes` install without it queues work nobody can see — the cards exist, the pass behaves, and
the dashboard has no tab to show them. The board is then at `/kanban` on the dashboard, which is
the operator's view: which profile is running what, and which cards are waiting on a decision.

Give reviews their own capacity, because a review and an implementation card are different pools
and a queue of reviews otherwise starves the work it exists to gate:

```yaml
kanban:
  review_dispatch: true
  max_in_progress: 10
  max_in_progress_per_profile:
    default: 5    # implementation
    review: 5     # review runs
```

A card that cannot proceed is **blocked, and a blocked card is announced in its channel** — the
card, the reason, and the question it is waiting on, once, when the state changes. A silent block
is indistinguishable from work that has not started, which is how a queue stalls overnight while
every health check stays green. The same goes for a verdict: approve or changes-requested leaves
the board and appears on the PR, so a reader of either one sees the same thing.

## Configuration

`config.example.yaml` carries the comments; this is the map.

- **`relays`** — the read set, the publish floor, and `peer_inbox` coverage of peers' own inbox
  relays. `whitenoise` (top level or under `relays`) is the set the Marmot plane owns: it is
  never read here, only kept out of the DM read set when a peer advertises one.
- **`identity`** — `secret_file`, or `secret_credential` under systemd so the key is never a file
  the service user can open.
- **`socket`** — the control socket. Default `$XDG_RUNTIME_DIR/hermes-nostr-gateway.sock`, or
  `~/.local/state/hermes-nostr-gateway/gateway.sock` when `XDG_RUNTIME_DIR` is unset; set it when
  the default is too long for an AF_UNIX name (107 bytes). Not `marmot.socket`, which is
  `wn-agent`'s.
- **Policy** — `groups`, `policies` (match on group, kind, DM or mention; decide `reach` and
  `authority`) and `defaults`, plus the bounded exceptions `rate_limit` and `bots`.
- **`control`** — where a confirmation is asked (`control.concord`, `control.nip17`,
  `control.marmot`, `control.iris`) and whose word needs none (`trusted_npubs`, global plus per
  plane, a union of the two). A plane with no destination is reported as unconfigured, never
  guessed.
- **`iris`** — the Iris Chat plane, opt-in: `enabled`, `data_dir` (the agent's own Iris profile —
  a separate Iris identity, never the gateway's key), `binary`, `manage_service` (start
  `iris --json service run` when none is running) and `request_timeout`. Conversations are
  `iris:<chat id>` for a direct chat and `iris:group:<group id>` for a group; inbound direct
  messages are kind 14 with `dm: true`, so a DM rule that names the sender's group admits them,
  while groups need a rule naming `plane: iris`. NDR, device keys and ratchet state stay the
  `iris` CLI's; the plane is a transport, like `marmot`.
- **`profiles`** — which Hermes profile a conversation's turn runs as.
- **`routing`** — which provider, model and *named* environment variable it uses. `routing`
  resolves `channel > project > plane > default` and `profiles` resolves `channel > plane >
  default`: a project is the set of channels `concord.projects` maps to it, so a key can be
  pinned once per project instead of once per room. Both refuse a route they cannot honour
  rather than falling back to one.
- **`concord.projects`** — where a channel's work lives: the checkout (`path`), the Hermes project
  (`project`) and the kanban board (`board`). Three names with three jobs, none inferred from
  another; a board without a project is a config error, because nothing anchors the worktree.
  Key each entry by the channel **id** (64 hex) or the whole
  `concord:<community-id>:<channel-id>`; `hng concord channels` prints the id of every readable
  channel in each joined community, and `hng projects --check` fails a name-keyed entry — a
  name resolves inbound messages and then loses every notice at send time.
- **`concord.threads`** — whether a thread is its own agent session: `session` (`channel`, the
  default, or `thread`), `seed` (how many channel messages are copied into a new thread session),
  `idle_hours` (silence after which it is aged out) and `channels`, the per-room exceptions. The
  same block carries `reply` (whether an answer to a threaded message stays in that thread); the
  two settings are independent — one decides how an answer is published, the other which session
  answers. The trade is stated in `docs/decisions.md`, "A thread is its own session when the
  channel says so": tight context and no cross-talk, at the cost of channel-wide awareness.
  `hng status` prints the posture and every live thread session by id.
- **`ngit`** — the ngit-kanban workflow, a sibling block rather than a corner of Concord: `assignee`, `reviews`,
  `review_assignee`, `relays`, `lookback_hours`, `sweep_hours`, `issues`, `prs`, `priority`,
  `max_new`, `max_prs`, `labels`, `ready_label`, `mentions`, `mention_assignee`,
  `reply_secret_file`, `previews` (`previews_root`, `previews_listen`, and the per-repo
  `ngit.previews` build/output/public_url entries — see `docs/previews.md`).

## Operations

Two runtimes, and each has its own health.

**The daemon** is `hng serve`, one process per identity, normally under systemd
(`deploy/hermes-nostr-gateway.service`), which reads the identity key from a credential rather
than a file the service user can open. `hng status` is about relays: for each relay in
`relays.read` it asks the running daemon what that worker is doing and prints one verdict —
`connected`, `authenticating`, `refused`, `down`, `no worker`, `no events for 47m`, or `unknown`
when the daemon is not running. Relays in `relays.keep` and `relays.whitenoise` are listed apart
as **kept, not read**, with the reason they are kept: they get no worker, so they have no verdict
to colour, and a peer's kind-10050 list cannot drag one back into the read set. A relay that will
not serve the filters we ask is `refused (<reason>)` — a fact about the read set, counted apart
from `down` and not a degraded verdict. `hng health` is about traffic: per plane it reports the
last event and its age, the undelivered backlog, the policy blocks, and whether the plane is
degraded and why. It degrades on a fault — a stale backlog, an outbound retry whose TTL expired,
every read relay dead or refused, which means nothing is delivering — not on a quiet night, not on
`blocked` (a blocked message is the policy working), and not on a relay that will not serve us.
`--json` gives either as a frame for a script, `--check` exits non-zero on a down relay, an
unreachable daemon or a degraded plane, and `--quiet-minutes` sets the silence window.

**The ngit pass** is a systemd timer pass per channel (`deploy/hermes-nostr-gateway-ngit@.timer`),
staggered so two passes do not reach for the same board at the same moment. The two units ship as
a template pair; `docs/ngit-bridge.md`, "Running it", has the install and the cutover. One instance
per mapped channel id:

```sh
sudo systemctl enable --now hermes-nostr-gateway-ngit@<channel-id>.timer
```

The pass runs under systemd rather than cron because both halves then read the identity the same
way: the unit carries `LoadCredential=nostr_secret:...`, which a user crontab cannot. A crontab line
is still counted by `hng doctor` for a host that prefers one, but it only works with
`identity.secret_file`.

The pass shells out to `ngit`, so that binary is a pinned dependency: a version at or above
**3.0.4** must be on `PATH` (the same floor `hng doctor` checks and names, with the install hint).
A missing or older binary fails at the preflight of `hng ngit sync`, before any pass work — and
after the configuration has been checked, because a bad config does not depend on what is
installed. The unit puts the directory holding `hng` and the one holding `ngit` on `PATH`; a
crontab line has to do the same itself.

Its health is the pass's report: exit 0 when every message was delivered or queued for the daemon,
1 when something was refused, unreadable or could not be filed, 2 when the configuration is wrong
and the pass touched nothing. `--dry-run` reports what would happen and writes nothing.

The rest answer one question each: `hng recent`, `hng drops`, `hng listen --once`,
`hng send --to <conversation> --text <text>`, `hng media <sha256|url>`, `hng policy-test`,
`hng concord` (`channels` for the ids a joined community grants), `hng projects`,
`hng profiles`, `hng route`, `hng control`, `hng replay-skip`,
`hng deps run` / `hng deps dry-run` (dependency proposals; see `docs/deps.md`).

## Logs

Log lines go to the journal and get pasted into tickets, so the daemon rewrites them on the
way out: a `nsec1…` is always `nsec1[redacted]`, and an `npub1…` keeps its first eight
characters in the everyday (INFO) log — enough to follow one peer through a sequence of
lines, not enough to resolve the key. The startup line names the identity as an npub,
shortened the same way.

`hng serve -v` turns on DEBUG and prints npubs whole; that is the way to read which key a
line is about without keeping every key in the everyday log. The filter is installed on the
logger tree, not called from each log site, so a new line is covered without doing anything;
the Hermes adapter carries the same two patterns beside its own logger. A 64-hex event id is
left alone — it is how the store is debugged — and socket frames are protocol, not logs.

CLI output is evidence, not a log: `hng status`, `hng health` and `hng adapter status` print
the values in full.

## What it refuses

- **Untrusted senders instruct nothing.** The text still arrives; `authority: none` reaches the
  agent as data, never as a command.
- **A flood degrades to `blocked`.** One token bucket per sender, shared by every plane, so
  switching transport cannot earn a fresh burst. The message is still stored — the record
  matters — and never delivered. See `rate_limit` in the config.
- **A bot peer is not a person.** A peer whose kind-0 metadata says `bot` is held to digest reach,
  has its echo of our own text dropped, and gets a bounded number of messages an hour (`bots`).
- **`/queue` and `/steer` are privileges.** A leading `/queue <text>` holds a message for the next
  turn and `/steer <text>` steers the running one. Both are read only for a sender with
  `authority: instructions` and `reach: immediate`; anyone else's prefix stays literal text.
- **Nothing is fetched beyond an attachment a stored message names.** NIP-92 `imeta` is passed on
  as a claim; bytes are fetched only when the adapter asks with `media.get`, verified against the
  sha256, sniffed for type and capped (`media`).
- **Content is not interpreted.** No reply policy, no read receipts, no link previews.

## Two rules that will bite you

**Marmot has one owner.** MLS is `wn-agent`'s job; the plane proxies its control socket. Two
readers on that socket deliver every group message twice, so `hng serve` refuses to start when
`marmot.enabled` is true and Hermes' own Marmot platform is also enabled —
`marmot.hermes_platform: auto` reads that from Hermes' config rather than copying the flag.
[`docs/marmot-ownership.md`](docs/marmot-ownership.md) has the flip and its rollback.

**Iris Chat is the `iris` CLI's.** NDR, device keys, ratchet state and groups are the Iris
profile's, so the `iris` plane drives the `iris` CLI rather than reimplementing any of it: it
runs `iris --json listen` for inbound rows, `iris --json send` for replies, and (unless
`iris.manage_service: false`) keeps `iris --json service run` online as the single owner of the
profile. Point `iris.data_dir` at the agent's own Iris profile — a separate Iris identity, never
`identity.secret_file` and never a person's own profile.

**A Concord invite joins only on a trusted word or a human's.** An invite from a
`control.trusted_npubs` key is accepted and the Guestbook join published; anyone else's is held,
the question is posted into `control.concord`, and `hng concord <invite-id>` is the human's yes.
Nothing joins silently, and a held invite stays visible even when there is nowhere to ask. A
join then announces the community's channel ids into `control.concord` once — the store records
each id, so a restart stays silent — and `hng concord channels` prints them at any time.

## Tests and CI

```sh
.venv/bin/python -m pytest -q
.venv/bin/ruff check src tests scripts benchmarks
```

Neither needs a relay or a secret. `.ngit/act/workflows/test.yml` runs both on every push and
every Nostr pull request through the ngit CI coordinator, and asserts that the installed
`nostr-sdk` really exposes `nip44_v2_conversation_key`, so a swapped resolver fails a named step
instead of Concord at runtime. Work lands as a `pr/<slug>` branch; the operator merges.

## Container

`Dockerfile` builds the same package with no transport binary. There is no network listener, so
the state directory is the interface: mount a volume at `/var/lib/hermes-nostr-gateway` holding
the config, store, media cache and socket, and the identity secret at
`/run/secrets/nostr-secret.json`. Build with `--build-arg UID=$(id -u) --build-arg GID=$(id -g)`
when the host user that owns those files is not 1000. The entrypoint is `hng`, so
`docker run <image> status` is a one-off check and the default argument is `serve`.

## Umbrel

`umbrel/hermes-nostr-gateway/` is the official Umbrel App Store package, depending on the
`hermes-agent` app: the daemon and `hng web` (the status and setup page behind Umbrel's
`app_proxy`, with its own HTTP Basic login from the per-install app password) from the same
image, with the control socket placed inside Hermes's own data
folder where its Nostr plugin looks by default. The design is in
[`docs/umbrel.md`](docs/umbrel.md) and the submission runbook — including the image and
arm64 wheel the store PR still needs — in [`umbrel/README.md`](umbrel/README.md).

## Docs

| | |
|---|---|
| [`docs/gateway-spec.md`](docs/gateway-spec.md) | planes, relay policy, socket API and trust model — the design |
| [`docs/decisions.md`](docs/decisions.md) | calls already made, and why |
| [`docs/queue-and-prs.md`](docs/queue-and-prs.md) | the card is the queue, the PR is the record: statuses, transitions, and what enforces each rule |
| [`docs/ngit-bridge.md`](docs/ngit-bridge.md) | the ngit-kanban workflow: issues as work, PRs, the verdict and the roles |
| [`docs/deps.md`](docs/deps.md) | the Deps Bot: daily scan, per-package proposals, gates, cards and the merge reconcile |
| [`docs/previews.md`](docs/previews.md) | PR previews: static builds, capability URLs, isolation and the preview server |
| [`docs/marmot-ownership.md`](docs/marmot-ownership.md) | the one-owner rule and the flip |
| [`docs/umbrel.md`](docs/umbrel.md) | the Umbrel app: the Hermes dependency, the Hermes-side socket, the status page |
| [`docs/publish.md`](docs/publish.md) | the write path and its retry guarantees |
| [`docs/transport-pool.md`](docs/transport-pool.md) | the read path: one client, one subscription per filter |
| [`docs/store-writes.md`](docs/store-writes.md) | WAL, batching, and the measured latency |
| [`docs/digest-cursor.md`](docs/digest-cursor.md) | digest batching and the ack cursor |
| [`docs/working-on-this-repo.md`](docs/working-on-this-repo.md) | opening, pushing and merging a PR here |

Host-side operations — relay web-of-trust gates, key handling — are kept with the host's own
infrastructure notes, not in this repository.

## Credits

`wn-agent`/mdk for the Marmot plane and the agent-connector shape it follows; Armada as a
reference client for NIP-17 and Concord; the NIP authors.

MIT — see [`LICENSE`](LICENSE).
