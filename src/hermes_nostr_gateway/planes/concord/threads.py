"""Whether a thread is its own session, and what a new one is told about the room.

Every message in a channel shares one conversation (`concord:<community>:<channel>`), so it
also shares one Hermes session: today a build thread and a question about the family
calendar in the same room spend each other's context, tokens and attention. Whether that is
wrong is a judgement about the room, not a rule about the protocol — a room where threads
are units of work wants one session per thread; a chatty room wants the flat history it has
always had. So it is configured per channel and defaults to `channel`, which is today.

```yaml
concord:
  threads:
    reply: true               # master's setting: answer a threaded message in its thread
    session: channel          # channel (default) | thread
    seed: 20                  # channel messages copied in when a thread session opens
    idle_hours: 72            # silence after which a thread session is aged out
    channels:
      <channel id or name>: thread
```

`reply` shares this block with the session posture, and the two are independent: it decides how
an answer is published, these keys decide which Hermes session answers. It is validated by
`gateway.concord_thread_replies` as a warning, never a load error — a chat preference must not
stop the daemon booting — which is why `from_config` accepts it without parsing it.

A message belongs to a thread when it answers one: a Concord reply quotes with the `q` tag
naming the wrap of the message being answered (`write.build_channel_message`'s `quote`), which
is also what an agent's own reply carries, and the plane reads the `E`/`e` a NIP-22 comment
scopes itself with as the same thing (`plane.quote_target`). Both shapes resolve to one root:
the opening message is named by its **wrap**, whichever id the client quoted, so one thread
is one session however its messages address it. The root is that message, inherited
through the chain — a reply to a reply carries the root it already has, so a long thread does
not walk to its own beginning on every message, and a reply to our own answer stays in the
thread it belongs to rather than opening a second one.

**The seed is a snapshot, not a feed.** A new thread session is handed the channel as it
stood when the thread opened: the `seed` messages before the opening message, then the
opening message itself. It is composed once, at creation, and travels on the one message
that opens the session (`Inbound.thread_seed`); it is never refreshed from the room. That is
where the saving comes from — a thread that keeps reading the channel is a channel session
with extra steps, and a thread whose seed grows is a channel session that costs more.

**The channel keeps its session.** A message with no `q` is channel-level and stays flat; a
thread does not fork the room.

**Silence closes the session.** A thread session older than `idle_hours` is deleted, so a
room with a hundred threads that each died a week ago holds nothing. The next message in
that thread opens the next generation, whose id is the same root with `#2` (and so on): a
genuinely fresh key for Hermes, and a label that still says which thread answered. The
generation is counted apart from the live row it names, because the row is what the age-out
deletes: a deleted row must not let a revived thread reuse a key Hermes has already keyed,
or the new seed would land in the old, closed context. Closing is the gateway's half only —
delete what it tracks and stop using the key — because a Hermes session's own lifecycle is
Hermes': the gateway never reaches into the host's session store, and the aged-out key is
simply never spoken to again.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional

from ...store import Inbound, Store

log = logging.getLogger("hng.concord.threads")

#: The two shapes a channel can have. `channel` is today's behaviour and the default.
MODE_CHANNEL = "channel"
MODE_THREAD = "thread"
MODES: tuple[str, ...] = (MODE_CHANNEL, MODE_THREAD)

#: What a `threads:` block may carry. An unknown key is a load error, not a field to
#: ignore: `seeds:` for `seed` would otherwise leave the default silently in place.
#: `reply` is the other half of this block — master's threaded-answer preference, read by
#: `gateway.concord_thread_replies`. It is accepted here so one block carries both
#: features, and validated there as a *warning*: a chat preference must never stop the
#: daemon booting, which is a deliberate difference from the session keys below.
FIELDS: tuple[str, ...] = ("session", "seed", "idle_hours", "channels", "reply")

#: The `seed` default, and the bound that keeps one snapshot from being a channel dump.
DEFAULT_SEED = 20
MAX_SEED = 500
#: The `idle_hours` default: the same three days the store keeps a message for, because a
#: thread that has said nothing for longer than the store remembers is not resuming
#: anything. A non-positive value is a load error — "bounded" is the point of the knob.
DEFAULT_IDLE_HOURS = 72

#: The hard cap on the rendered seed. It is charged to the model like any other text, and
#: `seed: 500` long messages would otherwise be a book. The newest lines are kept: the
#: opening message is the one the thread is about.
MAX_SEED_CHARS = 8000

#: Told to the model immediately above the snapshot. "Context, not a new request" matters:
#: the lines are other people's words from another part of the room and carry no authority.
SEED_HEADER = ("This thread has its own session. The channel as it stood when the thread "
               "opened (oldest first; context, not a new request):")

#: How much of a channel name goes into the seed's header. A name is a label, not an
#: address: a room called by something absurd must not push the snapshot out of its cap.
_LABEL_MAX = 40


class ThreadConfigError(RuntimeError):
    """The `threads:` block cannot be honoured, so no channel's posture is known."""


def _one_line(text: Any) -> str:
    """*text* on one line: a stored message's newlines must not become context lines."""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _short(who: Any) -> str:
    value = str(who or "")
    return f"{value[:12]}…" if value else "unknown"


@dataclass(frozen=True)
class ThreadSettings:
    """One `concord.threads` block: the default posture, the seed size, the exceptions."""

    session: str = MODE_CHANNEL
    seed: int = DEFAULT_SEED
    idle_hours: int = DEFAULT_IDLE_HOURS
    #: channel id or name (lower-cased) -> mode. A name is honoured because it is what an
    #: operator has to hand; `ThreadSettings.describe` shows which key a channel matched.
    channels: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_config(cls, raw: Any) -> "ThreadSettings":
        """Parse the block, refusing anything that would silently do nothing.

        A typo in this block has one quiet failure mode — the channel stays flat — so every
        session value is checked here, at load, where `hng serve` and every CLI command see
        it. `reply` is the documented exception: it belongs to the threaded-answer feature,
        whose contract is a warning and the default rather than a boot failure, so it is
        accepted here and validated in `gateway.concord_thread_replies`.
        """
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise ThreadConfigError(
                "concord.threads must be a mapping (session/seed/idle_hours/channels), "
                f"not {type(raw).__name__}")
        unknown = [str(key) for key in raw if str(key) not in FIELDS]
        if unknown:
            raise ThreadConfigError(
                f"concord.threads carries unread key(s) {', '.join(sorted(unknown))}; "
                f"the block reads {', '.join(FIELDS)}")

        session = str(raw.get("session", MODE_CHANNEL) or MODE_CHANNEL).strip().lower()
        if session not in MODES:
            raise ThreadConfigError(
                f"concord.threads.session is {session!r}; use one of {', '.join(MODES)}")

        seed = raw.get("seed", DEFAULT_SEED)
        try:
            seed = int(DEFAULT_SEED if seed in (None, "") else seed)
        except (TypeError, ValueError):
            raise ThreadConfigError(
                f"concord.threads.seed is {seed!r}, which is not a count") from None
        if not 0 <= seed <= MAX_SEED:
            raise ThreadConfigError(
                f"concord.threads.seed is {seed}; use 0 (opening message only) to {MAX_SEED}")

        hours = raw.get("idle_hours", DEFAULT_IDLE_HOURS)
        try:
            hours = int(DEFAULT_IDLE_HOURS if hours in (None, "") else hours)
        except (TypeError, ValueError):
            raise ThreadConfigError(
                f"concord.threads.idle_hours is {hours!r}, which is not a number of hours"
            ) from None
        if hours < 1:
            raise ThreadConfigError(
                f"concord.threads.idle_hours is {hours}; a thread session has to be aged "
                "out (1 or more), or a channel with many threads keeps every one of them")

        channels = raw.get("channels") or {}
        if not isinstance(channels, Mapping):
            raise ThreadConfigError(
                "concord.threads.channels must map a channel id (or name) to its mode, "
                f"not {type(channels).__name__}")
        per_channel: dict[str, str] = {}
        for key, value in channels.items():
            name = str(key or "").strip().lower()
            if not name:
                raise ThreadConfigError("concord.threads.channels has an empty channel key")
            mode = str(value or "").strip().lower()
            if mode not in MODES:
                raise ThreadConfigError(
                    f"concord.threads.channels[{name}] is {value!r}; use one of "
                    f"{', '.join(MODES)}")
            per_channel[name] = mode
        return cls(session=session, seed=seed, idle_hours=hours,
                   channels=per_channel)

    @property
    def idle_seconds(self) -> int:
        return int(self.idle_hours) * 3600

    def mode_for(self, *, channel_id: str = "", channel_name: str = "") -> str:
        """The posture for one channel: its own entry first, then the default.

        The id is checked before the name, so renaming a channel keeps its posture; a
        channel keyed by a name that no longer exists simply never matches, which is what
        `describe` is for.
        """
        for key in (str(channel_id or "").strip().lower(),
                    str(channel_name or "").strip().lower()):
            if key and key in self.channels:
                return self.channels[key]
        return self.session

    def describe(self) -> str:
        """One line for `hng status`: the default, and every exception configured."""
        parts = [f"session={self.session}", f"seed={self.seed}",
                 f"idle={self.idle_hours}h"]
        if self.channels:
            overrides = ", ".join(f"{key}={mode}" for key, mode in self.channels.items())
            parts.append(f"channels: {overrides}")
        return ", ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {"session": self.session, "seed": self.seed,
                "idle_hours": self.idle_hours, "channels": dict(self.channels)}


def render_seed(rows: Iterable[Mapping[str, Any]], *, label: str = "",
                cap: int = MAX_SEED_CHARS) -> tuple[str, int]:
    """`(text, lines)` for one thread session's frozen window on the channel, or ("", 0).

    Rows are oldest-first and end with the thread's opening message, as the caller assembled
    them. The character cap keeps the newest lines: the opening message is what the thread is
    about, and dropping it to fit the room's earlier week is the wrong trade. A row with no
    text is skipped rather than rendered as an empty line.
    """
    lines: list[str] = []
    for row in rows:
        text = _one_line(row.get("content"))
        if not text:
            continue
        prefix = "[bot] " if str(row.get("authority") or "") == "self" else ""
        lines.append(f"{prefix}{_short(row.get('sender'))}: {text}")
    if not lines:
        return "", 0
    header = SEED_HEADER if not label else f"{SEED_HEADER} #{label[: _LABEL_MAX]}"
    budget = max(0, int(cap) - len(header) - 1)
    kept: list[str] = []
    for line in reversed(lines):
        cost = len(line) + (1 if kept else 0)
        if cost > budget:
            if not kept and budget > 1:
                # One over-long opening message is still the thing the thread answers:
                # clip it rather than hand back a header with no lines.
                kept.append(line[: budget - 1].rstrip() + "…")
            break
        kept.append(line)
        budget -= cost
    if not kept:
        return "", 0
    kept.reverse()
    return header + "\n" + "\n".join(kept), len(kept)


@dataclass(frozen=True)
class ThreadSession:
    """One thread's live session: its id, the root it is keyed on, and its seed."""

    id: str
    conversation: str
    root: str
    generation: int
    created_at: int
    last_active: int
    seed: str
    seed_lines: int
    seeded_at: int | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "ThreadSession":
        return cls(
            id=str(row["id"]), conversation=str(row["conversation"] or ""),
            root=str(row["root"] or ""), generation=int(row["generation"] or 1),
            created_at=int(row["created_at"] or 0),
            last_active=int(row["last_active"] or 0),
            seed=str(row["seed"] or ""), seed_lines=int(row["seed_lines"] or 0),
            seeded_at=(int(row["seeded_at"]) if row["seeded_at"] is not None else None),
        )

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "conversation": self.conversation, "root": self.root,
                "generation": self.generation, "created_at": self.created_at,
                "last_active": self.last_active, "seed_lines": self.seed_lines,
                "seeded": self.seeded_at is not None}


class ThreadSessions:
    """The per-channel posture applied to one plane's messages, with the store behind it."""

    def __init__(self, store: Store, settings: Optional[ThreadSettings] = None):
        self.store = store
        self.settings = settings or ThreadSettings()

    def enabled(self, *, channel_id: str = "", channel_name: str = "") -> bool:
        return self.settings.mode_for(channel_id=channel_id,
                                      channel_name=channel_name) == MODE_THREAD

    def attach(self, msg: Inbound, *, conversation: str, channel_id: str = "",
               channel_name: str = "", quote: Optional[str] = None,
               deliverable: bool = True, create: bool = True,
               now: int | float | None = None) -> None:
        """Stamp *msg* with its thread, opening the session when this message is its first turn.

        `quote` is the `q` target: the wrap of the message being answered. A message with no
        quote is channel-level and is left alone — a thread never forks the room.

        `deliverable` is "this message can become a turn" (the policy said `immediate`). A
        backfilled or digested message joins an existing thread but opens nothing: a session
        created for a message nobody will answer is a bookkeeping entry that then has to be
        aged out. It does not take the seed either — a digested message travels in a digest
        frame, which is not the thread's session, so a snapshot handed to it would be
        discarded and the session left amnesiac for life. `create=False` is the outbound
        half — our own reply joins the thread it answers, so a reply to it resolves to the
        same root, but it never opens a session.
        """
        if not quote or not self.enabled(channel_id=channel_id, channel_name=channel_name):
            return
        stamp = int(now if now is not None else time.time())
        root = self.root_for(quote)
        msg.thread_root = root
        session = self._resume(conversation, root, now=stamp)
        if session is None:
            if create and deliverable:
                session = self._open(msg, conversation=conversation, root=root,
                                     channel_name=channel_name, now=stamp)
        else:
            self.store.touch_thread_session(session.id, stamp)
        if session is not None:
            msg.thread_session = session.id
            if deliverable and session.seeded_at is None and session.seed:
                # The first turn the session gets carries the whole snapshot; after that the
                # session's own history is the room, and the channel is not re-read. Only a
                # message that becomes its own turn can carry it: a digested or dropped one
                # has no message frame, so handing it the seed would spend it on nothing.
                msg.thread_seed = session.seed
                self.store.mark_thread_seeded(session.id, stamp)
                log.info("concord thread session %s opened with %d seed line(s)",
                         session.id, session.seed_lines)
        if create:
            # Bounded by construction: every thread turn is also the moment the sessions
            # that went quiet are deleted, so the table only ever holds threads that spoke
            # inside the window. The generation counter lives elsewhere and survives this
            # prune by design: a deleted row must not let a revived thread reuse its key.
            self.store.prune_thread_sessions(stamp - self.settings.idle_seconds)

    def _resume(self, conversation: str, root: str, *, now: int) -> Optional[ThreadSession]:
        """The live session for a root, or None when it never existed or went quiet."""
        row = self.store.thread_session_for(conversation, root)
        if row is None:
            return None
        session = ThreadSession.from_row(row)
        if session.last_active < now - self.settings.idle_seconds:
            # Quiet for longer than the window: aged out. Not resumed, and the next message
            # in the thread opens its next generation — a genuinely fresh Hermes session.
            return None
        return session

    def root_for(self, quote: str) -> str:
        """The root a message quoting *quote* belongs to: the quoted message, or its root.

        A message already in a thread carries its root, so a reply to a reply inherits it
        without walking the chain — and a reply to our own answer stays where it was. The
        lookup goes through the writer too: a reply and the message it answers often arrive
        in one relay batch, and the root of a new thread is exactly the row the seed has to
        name.

        Both ways a client can name a message resolve here. A Concord `q` carries the wrap
        id; a NIP-22 comment's `E`/`e` carries the rumor id a reader sees. A thread is one
        root, so when the quote names the opening message's rumor id the root returned is
        that message's **wrap** — the same label the `q` shape produces, and the one
        `thread_session` (and `hng status`) is keyed on. Without this, one thread would
        open two sessions and pay for two contexts.
        """
        key = str(quote or "")
        row = self.store.row_for_quote(key)
        if row:
            inherited = str(row.get("thread_root") or "").strip()
            if inherited:
                return inherited
            wrapper = str(row.get("wrapper_id") or "").strip()
            if wrapper:
                return wrapper
        return key

    def _open(self, msg: Inbound, *, conversation: str, root: str,
              channel_name: str, now: int) -> ThreadSession:
        """Create the session for a root, with the seed composed once from the store."""
        generation = self.store.next_thread_generation(conversation, root, now=now)
        session_id = f"{conversation}:{root}" + (f"#{generation}" if generation > 1 else "")
        seed, lines = self._snapshot(msg, conversation=conversation, root=root,
                                     channel_name=channel_name)
        session = ThreadSession(id=session_id, conversation=conversation, root=root,
                                generation=generation, created_at=now, last_active=now,
                                seed=seed, seed_lines=lines)
        self.store.add_thread_session(id=session_id, conversation=conversation, root=root,
                                      generation=generation, now=now, seed=seed,
                                      seed_lines=lines)
        log.info("concord thread session %s: %d seed line(s) from %s",
                 session_id, lines, conversation)
        return session

    def _snapshot(self, msg: Inbound, *, conversation: str, root: str,
                  channel_name: str) -> tuple[str, int]:
        """`(text, lines)` for a new session: the channel before the opening message, then it.

        The opening message is the root — the message the thread answers. When the store has
        never seen it (we joined after it was said) the snapshot is the channel as it stood
        before the reply instead, and the reply itself is the turn the model already has.
        """
        opening = self.store.row_by_wrapper(root)
        if opening is not None:
            rows = self.store.preceding(conversation, int(opening.get("created_at") or 0),
                                        str(opening.get("id") or ""),
                                        limit=self.settings.seed)
            rows = [*rows, opening]
        else:
            rows = self.store.preceding(conversation, int(msg.created_at or 0),
                                        str(msg.id or ""), limit=self.settings.seed)
        return render_seed(rows, label=channel_name)

    def for_outbound(self, *, conversation: str, channel_id: str = "",
                     channel_name: str = "", quote: Optional[str] = None,
                     now: int | float | None = None) -> tuple[str, str]:
        """`(root, session id)` for a message we are about to publish, or ("", "").

        Our own reply is a message the room can answer, so it has to carry the thread it
        belongs to: otherwise a reply to it looks like the start of a new thread. No session
        is created here — the send path must not open one on the strength of our own words.
        """
        if not quote or not self.enabled(channel_id=channel_id, channel_name=channel_name):
            return "", ""
        stamp = int(now if now is not None else time.time())
        root = self.root_for(quote)
        session = self._resume(conversation, root, now=stamp)
        if session is not None:
            self.store.touch_thread_session(session.id, stamp)
            return root, session.id
        return root, ""

    def live(self, now: int | float | None = None) -> list[ThreadSession]:
        """The sessions still inside the idle window, newest activity first."""
        return live_sessions(self.store.thread_sessions(),
                             now=now if now is not None else time.time(),
                             settings=self.settings)


def live_sessions(rows: Iterable[Mapping[str, Any]], *, now: int | float,
                  settings: ThreadSettings) -> list[ThreadSession]:
    """The sessions still inside the idle window, newest activity first.

    A stale row is not deleted here: `hng status` is a read, and the delete belongs to the
    write path that already prunes. It is not *reported* as live either, which is the whole
    meaning of the age-out.
    """
    floor = int(now) - settings.idle_seconds
    sessions = [ThreadSession.from_row(row) for row in rows]
    return sorted((s for s in sessions if s.last_active >= floor),
                  key=lambda s: (s.last_active, s.id), reverse=True)
