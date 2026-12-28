# Nostr for Hermes

Nostr as a Hermes platform. Everything Nostr — NIP-17 and NIP-04 DMs, kind-1 mentions and the
NIP-22 comments that answer them, feeds, Concord channels, Marmot groups — arrives as one message
stream, and one policy decides what is worth waking an agent for.

This directory is the **adapter only**. The daemon behind it,
[`hermes-nostr-gateway`](https://github.com/dadofsambonzuki/hermes-nostr-gateway), holds the Nostr
keys, talks to the relays and makes that policy; it is not installed by this pin. Without it the
plugin loads, registers the platform, and has nothing to talk to.

| | |
|---|---|
| **Platform name** | `nostr` |
| **Transport** | the daemon's Unix socket, one local connection |
| **Hermes** | 0.22.1 or newer |
| **OS** | Linux or macOS — an AF_UNIX socket with a `SO_PEERCRED` peer check, so not Windows |

## Install

From the catalog, pinned to the reviewed commit:

```sh
hermes plugins install nostr
```

Or from a checkout of the daemon, which keeps the hand-copied adapter in step with the build:

```sh
hng adapter install        # back up the live copy, write this build's adapter.py, verify it
hermes gateway restart     # the adapter is imported at startup
```

The adapter is a copy on purpose: `adapter.py` in this directory is canonical and Hermes loads a
copy at `$HERMES_HOME/plugins/nostr/adapter.py`. `hng adapter status` prints both SHA-256 hashes
and says whether the gateway started before the live copy was written.

Then point the plugin at the daemon and name a home:

```sh
hermes config set plugins.nostr.socket_path ~/.local/state/hermes-nostr-gateway/gateway.sock
hermes config set plugins.nostr.home_channel <peer-hex>
```

`NOSTR_GATEWAY_SOCKET` and `NOSTR_HOME_CHANNEL` do the same, and win where both are set.

## Settings

| Setting | Meaning |
|---|---|
| `socket_path` | The daemon's Unix socket. Unset, `~/.local/state/hermes-nostr-gateway/gateway.sock` — the adapter's only fallback, with no `$XDG_RUNTIME_DIR` branch. The daemon's own unset default *is* `$XDG_RUNTIME_DIR/hermes-nostr-gateway.sock` when that is set, so a daemon running under `XDG_RUNTIME_DIR` needs this (or `NOSTR_GATEWAY_SOCKET`) set explicitly to the same path |
| `home_channel` | The peer a message with no conversation goes to, and where cron delivery lands |
| `dedupe_window_s` | Seconds inside which an identical message to the same peer is a replay and is dropped (default 60). `0` disables the windowed rule and leaves only the recovered-reply one |
| `channel_context` | Room history that rides with a channel turn as background, never as a trigger: on by default at 20 messages / 8 000 characters / 2 hours. `false` pays nothing; a mapping changes `max_messages`, `max_chars`, `max_age_secs`. DMs and Marmot groups never carry it |
| `peers_file` | Where destinations that have written to this adapter are remembered across restarts. Default `$HERMES_HOME/state/nostr-adapter-peers.json`. Precedence: a profile-scoped `NOSTR_PEERS_FILE` wins over this setting; a plain shell `NOSTR_PEERS_FILE` is used only when neither is set. The file is a JSON object with a `peers` mapping of chat id → last seen (unix seconds) and a `version` field, kept to the last 30 days and the newest 500 entries, written at mode 0600 |

## Environment

All optional. A value set here beats the setting of the same name.

| Variable | Meaning |
|---|---|
| `NOSTR_GATEWAY_SOCKET` | the daemon's Unix socket |
| `NOSTR_GATEWAY_COMMANDS` | where the command catalogue is written (default: `commands.json` beside the socket) |
| `NOSTR_HOME_CHANNEL` | home and cron delivery target |
| `NOSTR_CONTROL_CHANNEL` | comma-separated npubs that may receive control-plane notices — naming one is the only exception to dropping control text |
| `NOSTR_PEERS_FILE` | the peer-memory file (default `$HERMES_HOME/state/nostr-adapter-peers.json`): destinations that have written here, kept across restarts for 30 days (newest 500) |
| `NOSTR_ALLOWED_USERS` | comma-separated pubkeys allowed to message Hermes (advisory: the daemon's policy is authoritative) |
| `NOSTR_ALLOW_ALL_USERS` | accept any sender; the daemon still applies its own policy |
| `NOSTR_MEDIA` | `0`/`false`/`no`/`off` stops delivery fetching attachments; a refusal is named in the message text |
| `NOSTR_DEDUPE_WINDOW_S` | the dedupe window, in seconds |

## What it does

- **One stream, one policy.** The adapter does not score a message; reach and authority are the
  daemon's verdict, and a frame that arrives is already meant for an agent.
- **Destinations that have written here are remembered.** The home channel, a nominated control
  channel and any peer or room that has written here may be addressed; the last set is kept on
  disk so a scheduled send to a room survives a restart (see Disclosure).
- **A room turn is not answered blind.** When a channel frame is a turn, recent room history rides
  along as context under the `channel_context` caps. DMs get none.
- **Replays are dropped, not re-answered.** Hermes' delivery ledger re-sends a reply it could not
  prove landed; the adapter recognises an identical send inside the window and settles it without
  a second turn.
- **Approvals work on a surface with no buttons.** A prompt names the typed answer
  (`/approve once|session|always`, `/deny`) and the reactions that stand for them — 👍 (or
  ❤️ / ✅ / +) for approve once, 👎 (or -) for deny — listing only the choices the host
  actually offers.
- **Reactions can answer a question — and only some do.** A reaction in the yes set
  (`👍 ✅ ✔ ✔️ ☑️ + ＋`) is a yes and one in the no set (`👎 ❌ ✖ ✖️ ✗ - －`) is a no. From a
  sender the daemon grants `instructions` authority, either
  is delivered as a short turn — `[reaction] 👍 — yes (to message 1a2b3c4d)` — in a DM, on a
  note or in a Concord channel; any other emoji, or a reaction from a sender without that
  authority, is acknowledged and dropped, never a turn. A reaction that answered an approval
  prompt is spent: it is not read as a yes to whatever came next.
- **Sending from outside the process.** The plugin registers a standalone sender that dials the
  same socket, so `hermes send --to nostr:<pubkey|npub|concord:<community>:<channel>|marmot:<group>>`
  and a cron job with `deliver=nostr` reach the daemon from any shell. It carries no second
  allowlist and no identity of its own.
- **The slash menu a client can see.** On load the adapter writes the Hermes command list to
  `commands.json` beside the daemon socket, and a configured npub home or control channel can
  render it in a client.

## Disclosure

- **It holds no keys and speaks to no relay itself.** Its only network-shaped act is the Unix
  socket: the daemon's identity, relays and trusted senders are all on the other side of it, and
  are described in the daemon's own README.
- **It writes three files.** In the catalogue directory it writes `commands.json`, the command
  catalogue, and `commands.status.json`, the outcome of that write — whether it succeeded, how
  many commands it wrote, the error when it failed, and when — which the daemon's `status` verb
  reports. The directory is `~/.local/state/hermes-nostr-gateway/`, unless
  `NOSTR_GATEWAY_COMMANDS` names the catalogue file or `NOSTR_GATEWAY_SOCKET` moves the default
  beside that socket. And it keeps a peer-memory file, by default
  `$HERMES_HOME/state/nostr-adapter-peers.json` (or the path in `NOSTR_PEERS_FILE` / the
  `peers_file` setting): a JSON object with `version: 1` and a `peers` mapping of chat ids that
  have written to the adapter → the last time each was seen (unix seconds), written at mode
  0600, pruned on load to entries from the
  last 30 days and the newest 500, and written only when a new destination appears. It is what
  lets a scheduled send to a room that has written before survive a restart; deleting it is
  safe — the set re-learns from whoever writes in. Each write stages a `*.tmp` beside its
  target and renames it into place, so a reader never sees half a file. No other path is
  written.
- **It runs no commands and needs no binary.** An `npub` destination is decoded to hex in this
  process (bech32, checksum verified), so `NOSTR_HOME_CHANNEL` and `NOSTR_CONTROL_CHANNEL` take
  either form on any host, with nothing extra installed.
- **No background processes** of its own: the adapter runs inside the Hermes gateway, and the
  daemon is a service the operator runs and owns.
- **Trust is not decided here.** `NOSTR_ALLOWED_USERS` and `NOSTR_ALLOW_ALL_USERS` are handed to
  Hermes' own admission check; a sender the daemon distrusts never becomes a message.

## Links

- Daemon, docs and the shipped agent skill: <https://github.com/dadofsambonzuki/hermes-nostr-gateway>
- Why it is built this way: [`docs/decisions.md`](https://github.com/dadofsambonzuki/hermes-nostr-gateway/blob/master/docs/decisions.md)
- The catalog entry: [hermes-agent.nousresearch.com/marketplace/nostr](https://hermes-agent.nousresearch.com/marketplace/nostr)
