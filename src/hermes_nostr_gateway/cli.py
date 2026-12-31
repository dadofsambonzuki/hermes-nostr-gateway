"""`hng` — the dogfood CLI. Same core the socket server will expose."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Sequence

import yaml

from .bots import BotRegistry
from .checkout import inspect as inspect_checkout
from .control import ControlConfig, as_hex
from .crypto import CryptoError, SdkCrypto, npub_encode, parse_secret, pubkey_from_secret
from .fetch import fetch_many_blocking, stream_events
from .health import (
    BAD,
    DEFAULT_PENDING_STALE_MINUTES,
    counts_text,
    default_planes,
    health_report,
    human_age,
    outbox_lines,
    relay_counts,
    relay_verdicts,
    render,
    render_health,
    reports_event_times,
    running_but_unconfigured,
    stale_rows,
)
from .logs import configure_logging
from .media import MediaError, media_config, resolve_attachment
from .planes.concord.channels import is_conversation as is_concord_conversation
from .planes.nip17 import Nip17Plane
from .policy import Policy
from .profiles import (
    PLANES,
    ProfilesConfigError,
    channels_from_invites,
    hermes_profile_state,
    load_profiles,
)
from .projects import Project, ProjectMap, checks_for, load_registry, project_for_conversation
from .publisher import publish
from .roles import roles_from_config
from .routing import Route, Router, RoutingConfigError
from .store import Store, drops_ttl_seconds, wrap_ttl_seconds

DEFAULT_CONFIG = Path("config.yaml")

#: How long a `send` (a real publish to several relays) may take before the CLI gives up.
SEND_TIMEOUT_S = 180.0


def resolve_config_path(path: str | None = None) -> Path | None:
    """The file `load_config` would read, so a caller can name it back to the operator.

    Routing needs it: `routing.env_file` defaults to a `.env` beside the config, and an error
    has to say which file it looked in.
    """
    for candidate in (path, os.environ.get("HNG_CONFIG"), str(DEFAULT_CONFIG),
                      str(Path.home() / ".config/hermes-nostr-gateway/config.yaml")):
        if candidate and Path(candidate).exists():
            return Path(candidate)
    return None


def load_config(path: str | None = None) -> dict[str, Any]:
    found = resolve_config_path(path)
    if found is None:
        raise SystemExit("no config found: pass --config or create config.yaml")
    with open(found) as fh:
        return yaml.safe_load(fh) or {}


def read_secret_file(path: str | Path) -> str:
    """Read a key file: the account JSON, or a file holding the key itself.

    A systemd credential is the source file copied byte for byte, so both shapes arrive
    here; a raw hex file usually has a trailing newline from `echo`/`install`, which is
    stripped. Never include the value in an error.
    """
    location = Path(path)
    try:
        text = location.read_text().strip()
    except OSError as exc:
        raise SystemExit(f"{location}: cannot read the identity key: {exc.strerror}") from None
    if not text:
        raise SystemExit(f"{location}: the identity key file is empty")
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{location}: not valid JSON ({exc.msg})") from None
        secret = data.get("secret_key_hex") or data.get("secret_key")
        if not secret:
            raise SystemExit(f"{location}: no secret_key_hex or secret_key in the JSON")
        return str(secret).strip()
    return text


def credential_path(name: str) -> Path:
    """Where systemd puts `LoadCredential=<name>:<source>` for this service.

    `$CREDENTIALS_DIRECTORY` is a per-unit tmpfs that systemd mounts for a service with at
    least one LoadCredential=; the value never reaches the environment, which is the point.
    """
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        raise SystemExit(
            f"identity.secret_credential: {name!r} needs $CREDENTIALS_DIRECTORY, which "
            "systemd sets for a unit with LoadCredential=. Add "
            f"LoadCredential={name}:<root-owned file> to the unit and start it under "
            "systemd, or set identity.secret_file instead"
        )
    path = Path(directory) / name
    if not path.exists():
        raise SystemExit(
            f"identity.secret_credential: {name!r} is not in $CREDENTIALS_DIRECTORY "
            f"({directory}); check the unit's LoadCredential= line"
        )
    return path


def _checked_secret(secret: str, source: str) -> str:
    """Normalise to hex, and name the source when it is not a key at all."""
    try:
        return parse_secret(secret)
    except CryptoError as exc:
        raise SystemExit(f"{source}: {exc}") from None


def reviewer_keys(ngit_cfg: Any) -> tuple[str, ...]:
    """The review identities configuration names: `ngit.reviewers`, and the review role.

    Additive in both directions. `ngit.reviewers` adds keys that are not maintainers -- an
    outside reviewer -- and it no longer *replaces* the review role: when
    `ngit.review_secret_file` names the review role's key, the public half is always in the
    list, because that key signs the verdict the pass publishes and a pass that cannot read
    its own verdict back opens a review it can never close. One source of truth for the role,
    rather than a second list someone must keep in step.
    A key file that cannot be read is a warning, not a dead pass: no reviewers means no
    verdict is accepted, which is the safe direction.
    """
    if not getattr(ngit_cfg, "verdicts", True):
        return ()
    keys = [str(who) for who in getattr(ngit_cfg, "reviewers", ()) if str(who or "").strip()]
    path = str(getattr(ngit_cfg, "review_secret_file", "") or "").strip()
    if path:
        try:
            secret = _checked_secret(read_secret_file(os.path.expanduser(path)),
                                     f"ngit.review_secret_file {path}")
            keys.append(pubkey_from_secret(secret))
        except (SystemExit, CryptoError) as exc:
            print(f"ngit: reviewers unavailable ({exc}); no verdict will be applied",
                  file=sys.stderr)
    return tuple(dict.fromkeys(keys))


def review_allowlist(ngit_cfg: Any, maintainers: Sequence[str] = ()) -> tuple[str, ...]:
    """Who may state a verdict: the repository's maintainers, then the configured reviewers.

    A maintainer already owns the repository -- they push to it and publish its merge and
    close statuses -- so their word on one of its PRs is the same word as a merge. The verdict
    allowlist is therefore inherited from the maintainers (`ngit.maintainers` unioned with the
    repository announcement's own list, passed in) rather than copied into `ngit.reviewers` and
    kept in step by hand. `ngit.reviewers` stays what it says: additional keys that are not
    maintainers, plus the review role's own key. `verdicts: false` is still nobody.
    """
    if not getattr(ngit_cfg, "verdicts", True):
        return ()
    return tuple(dict.fromkeys(
        (*maintainers, *getattr(ngit_cfg, "maintainers", ()), *reviewer_keys(ngit_cfg))))


def secret_from(cfg: dict[str, Any]) -> str:
    """The identity key, from the first source the config names.

    `secret_credential` is what a service should use: systemd copies the key into
    `$CREDENTIALS_DIRECTORY`, mode 0400, and it appears in neither `systemctl show` nor
    the process environment — so no child process inherits it. `secret_env` and
    `secret_file` remain for a hand-run CLI and for the container.
    """
    identity = cfg.get("identity") or {}
    if identity.get("secret_credential"):
        name = str(identity["secret_credential"])
        path = credential_path(name)
        return _checked_secret(read_secret_file(path), f"credential {name!r} ({path})")
    if identity.get("secret_env"):
        name = str(identity["secret_env"])
        try:
            value = os.environ[name]
        except KeyError:
            raise SystemExit(f"identity.secret_env: ${name} is not set") from None
        return _checked_secret(value, f"environment ${name}")
    if not identity.get("secret_file"):
        raise SystemExit("identity: set secret_credential, secret_env or secret_file")
    path = os.path.expanduser(str(identity["secret_file"]))
    return _checked_secret(read_secret_file(path), f"secret_file {path}")


def review_secret_from(cfg: dict[str, Any], ngit_cfg: Any) -> tuple[str, str]:
    """The review role's key and, when it cannot be used, the reason it cannot.

    The review identity is a bot role's own voice, not the host's: a verdict signed with the
    gateway's key is the PR author reviewing their own work, and the merge guard refuses that
    as a second signature. A path is the only form accepted -- the value never goes into a
    config that is tracked, and it never appears in the reason.
    """
    path = str(getattr(ngit_cfg, "review_secret_file", "") or "").strip()
    if not path:
        return "", ("ngit.review_secret_file is not set: the verdict is not published on "
                    "the PR")
    located = os.path.expanduser(path)
    secret = _checked_secret(read_secret_file(located), f"ngit.review_secret_file {located}")
    if pubkey_from_secret(secret) == pubkey_from_secret(secret_from(cfg)):
        return "", (f"ngit.review_secret_file ({located}) holds the gateway's own key: a "
                    "verdict signed with it is a self-review, so none is published")
    return secret, ""


def _decode_npub(npub: str) -> str:
    from .fetch import hex_of

    return hex_of(npub)


def normalise_groups(cfg: dict[str, Any]) -> dict[str, Any]:
    """Groups are authored as npubs but events carry hex, so normalise once, here.

    Keeping this in the CLI (not in Policy) leaves the policy engine dependency-free
    and unit-testable without a decode backend.
    """
    groups = cfg.get("groups") or {}
    return {name: [_decode_npub(m) if str(m).startswith("npub") else m for m in members]
            for name, members in groups.items()}


def normalise_deny(cfg: dict[str, Any]) -> list[str]:
    """The deny list in the same form as `groups`: npubs in config, hex in events.

    A deny entry is a pubkey, not a group name, so it is a flat list. One that cannot be
    decoded is kept as written: a bad entry then refuses nothing rather than stopping the
    gateway from starting, and `hng doctor` is where a malformed key belongs.
    """
    denied: list[str] = []
    for member in cfg.get("deny") or []:
        text = str(member or "").strip()
        if not text:
            continue
        if text.startswith("npub"):
            try:
                text = _decode_npub(text)
            except Exception:  # noqa: BLE001 - keep the literal; it matches no event
                pass
        denied.append(text.lower())
    return denied


def build(cfg: dict[str, Any]) -> tuple[SdkCrypto, Store, Policy, Nip17Plane]:
    crypto = SdkCrypto(secret_from(cfg))
    store_path = Path(os.path.expanduser(cfg.get("store", "gateway.db")))
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(store_path, identity=crypto.our_pubkey())
    # The CLI reads bot flags from the store but never fetches one: a one-shot command
    # should not spend a child process on a profile, and the daemon owns discovery.
    policy = Policy(
        {"groups": normalise_groups(cfg), "deny": normalise_deny(cfg),
         "policies": cfg.get("policies"), "defaults": cfg.get("defaults"),
         "rate_limit": cfg.get("rate_limit"), "bots": cfg.get("bots")},
        bot_lookup=BotRegistry(store).is_bot,
        echo_lookup=lambda peer, since: [row["content"] or ""
                                         for row in store.recent_outbound(peer, since)],
    )
    # `hng listen` records a verified invite exactly as the daemon does, and decides
    # nothing: a join is a relay write, and the control pane in front of it lives in the
    # daemon (`decide_invite`) or in `hng concord <id>`. Without this the invites a
    # one-shot listener saw would be dropped unrecorded.
    from .planes.concord.plane import ConcordPlane
    from .planes.concord.threads import ThreadSettings

    threads = ThreadSettings.from_config((cfg.get("concord") or {}).get("threads"))
    concord = ConcordPlane(store, control=ControlConfig.from_config(cfg.get("control")),
                           threads=threads)
    return crypto, store, policy, Nip17Plane(crypto, store, policy,
                                             on_invite=concord.handle_invite)


def to_hex(who: str) -> str:
    from .fetch import hex_of

    return hex_of(who)


def print_message(msg, as_json: bool) -> None:
    if as_json:
        print(json.dumps(msg.to_frame(), separators=(",", ":")))
        return
    import datetime
    when = datetime.datetime.fromtimestamp(msg.created_at, datetime.UTC).strftime("%d %b %H:%M")
    print(f"[{when}] {msg.sender[:12]}… ({msg.reach}/{msg.authority}) {msg.content}")


async def found(plane: Nip17Plane, relay: str, event: dict, args) -> None:
    msg = plane.handle(relay, event)
    if not msg:
        return
    if msg.reach == "drop":
        # A blocked message has no business looking like chat in a dogfood CLI.
        print(f"[blocked] {msg.sender[:12]}… reason={msg.blocked_reason or 'not_allowlisted'}",
              file=sys.stderr)
        return
    print_message(msg, args.json)
    if args.mark_read:
        plane.store.mark_delivered([msg.id])


def cmd_listen(args) -> int:
    from .gateway import relay_read_plan

    cfg = load_config(args.config)
    crypto, store, policy, plane = build(cfg)
    secret = secret_from(cfg)
    # `relays.read` may pin a per-relay kind set ({url, kinds}); listen only speaks
    # NIP-17, so the pin is respected but NIP-04 kind 4 is not a listen default.
    relays, relay_kinds = relay_read_plan(cfg)

    def kinds_for(relay: str) -> tuple[int, ...]:
        return relay_kinds.get(relay) or (1059,)

    if args.once:
        since = int(time.time()) - args.since_hours * 3600 if args.since_hours else None
        total = 0
        # One bounded read per relay rather than one REQ across all of them: the
        # per-relay count is the row `hng status` shows as history, and a relay that
        # refuses a kind must not cost the others their results.
        for relay in relays:
            try:
                events = fetch_many_blocking(relays=[relay], kinds=kinds_for(relay),
                                             p_tag=plane.me, limit=args.limit, since=since,
                                             secret=secret)
            except Exception as exc:  # noqa: BLE001 - report, do not crash
                store.note_relay(relay, error=str(exc)[:200])
                continue
            store.note_relay(relay, events=len(events))
            for event in events:
                msg = plane.handle(relay, event)
                if msg:
                    print_message(msg, args.json)
                    total += 1
        print(f"-- {total} new message(s) across {len(relays)} relays", file=sys.stderr)
        return 0

    async def deliver(relay: str, event: dict) -> None:
        await found(plane, relay, event, args)

    async def stream() -> None:
        # `-p me` is not optional: a kind-1059 subscription without it is a firehose of
        # every wrap on the relay. `stream_events` scopes it and answers NIP-42 in
        # process as our identity, so the key is never in an argv or a child's env.
        # A pinned kind set is a per-relay filter, and a REQ is all-or-nothing at the
        # relay: group the read set by kind set, one stream per group, so no relay is
        # asked for a kind it refuses.
        groups: dict[tuple[int, ...], list[str]] = {}
        for relay in relays:
            groups.setdefault(kinds_for(relay), []).append(relay)
        tasks = [asyncio.create_task(stream_events(
                     relays=group, kinds=kinds, p_tag=plane.me, on_event=deliver,
                     secret=secret))
                 for kinds, group in groups.items()]
        try:
            await asyncio.gather(*tasks)
        except KeyboardInterrupt:
            for task in tasks:
                task.cancel()

    try:
        asyncio.run(stream())
    except KeyboardInterrupt:
        pass
    return 0


def recipient_relays(cfg: dict[str, Any], peer: str) -> list[str]:
    from .fetch import fetch_first_blocking

    relays = list(cfg["relays"].get("publish", []))
    event = fetch_first_blocking(relays=relays[:2], kinds=[10050], author=peer)
    for tag in (event or {}).get("tags", []):
        if tag and tag[0] == "relay" and len(tag) > 1 and tag[1] not in relays:
            relays.append(tag[1])
    return relays[:6]


def send_to_channel(args, cfg: dict[str, Any], conversation: str) -> int:
    """Hand a channel reply to the daemon, which already holds the community.

    A one-shot CLI would have to fetch the community and derive the channel's keys — the
    read path over again. The running gateway has both, and `send` is the same op a DM
    takes, so a reply into a channel has one implementation and one signer.
    """
    from .gateway import default_socket_path
    from .server import request

    socket_path = Path(os.path.expanduser(
        os.path.expanduser(str(cfg.get("socket") or default_socket_path()))))
    try:
        # A channel reply is a publish, not a lookup: send it with the same patience the
        # DM path gets, not the 3s that `status` uses. 3s times out mid-publish and the
        # caller reports "needs the running daemon" for a daemon that is answering fine.
        frame = asyncio.run(request(socket_path, {
            "op": "send", "to": conversation, "text": args.text,
            "reply_to": args.reply_to}, timeout=SEND_TIMEOUT_S))
    except (OSError, TimeoutError, ValueError) as exc:
        print(f"a channel reply needs the running daemon: {exc}", file=sys.stderr)
        return 1
    if frame.get("type") == "error":
        print(f"  {conversation} -> FAILED ({frame.get('error') or 'refused'})",
              file=sys.stderr)
        return 1
    errors = frame.get("errors") or {}
    for per_relay in (frame.get("relays") or {}).values():
        for relay, ok in per_relay.items():
            print(f"    {relay}: {'ok' if ok else errors.get(relay, 'failed')}")
    ok = bool(frame.get("ok"))
    detail = f" ({frame['error']})" if not ok and frame.get("error") else ""
    print(f"  {conversation} -> {'sent' if ok else 'FAILED'}{detail}")
    return 0 if ok else 1


def cmd_send(args) -> int:
    cfg = load_config(args.config)
    if is_concord_conversation(args.to):
        return send_to_channel(args, cfg, str(args.to).strip())
    if str(args.to or "").strip().lower().startswith("iris:"):
        # The Iris profile/service belongs to the daemon; a one-shot CLI cannot hold
        # it, so route the send over the socket like a Concord channel reply.
        return send_to_channel(args, cfg, str(args.to).strip())
    crypto, store, policy, plane = build(cfg)
    secret = secret_from(cfg)
    peer = to_hex(args.to)
    rumor = crypto.build_rumor(args.text, peer, reply_to=args.reply_to)
    wraps = {"peer": crypto.wrap(rumor, peer), "self": crypto.wrap(rumor, plane.me)}
    relays = recipient_relays(cfg, peer)
    ok_peer = False
    for label, wrap in wraps.items():
        # Durable before attempted, retried from the stored event rather than re-wrapped,
        # and published through the same function the daemon uses, so NIP-42 signs as us
        # in this process rather than as whatever key a child would have held (spec §3, §7).
        recipient = peer if label == "peer" else plane.me
        store.record_wrap(wrap, rumor["id"], recipient, relays)
        results = publish(wrap, relays, secret=secret)
        for relay, (ok, error) in results.items():
            store.mark_wrap(wrap["id"], relay, ok=ok, error=error)
            if not ok:
                print(f"    {relay}: {error}", file=sys.stderr)
        published = [relay for relay, (ok, _) in results.items() if ok]
        print(f"  {label:5} {wrap['id'][:12]}… -> {', '.join(published) or 'FAILED'}")
        if label == "peer":
            ok_peer = bool(published)
    if ok_peer:
        from .store import Inbound
        store.add(Inbound(
            id=rumor["id"], wrapper_id=wraps["peer"]["id"], sender=plane.me,
            kind=rumor.get("kind", 14), created_at=int(rumor["created_at"]),
            content=args.text, conversation=peer, reply_to=args.reply_to,
            reach="sent", authority="self", rule="outbound", why="sent by us",
        ))
        store.mark_delivered([rumor["id"]])
    return 0 if ok_peer else 1


def thread_lines(settings, sessions, *, now: float) -> list[str]:
    """The status lines for thread sessions: the posture, then one line per live session.

    Both shapes are named, which is the point: `session=channel` with no lines is the flat
    room everybody had before, and a line per live session is a thread that answers in its
    own session — `concord:<community>:<channel>:<root>`, the same id the adapter keys it by.
    """
    head = f"threads:  {settings.describe()}"
    if not sessions:
        return [head + "; no thread session live"]
    lines = [f"{head}; {len(sessions)} thread session(s) live"]
    width = max(len(session.id) for session in sessions)
    for session in sessions:
        lines.append(f"  {session.id:<{width}}  idle {human_age(now - session.last_active)}"
                     f"  {session.seed_lines} seed line(s)")
    return lines


def cmd_status(args) -> int:
    from dataclasses import replace

    from .gateway import default_socket_path, kept_relays, relay_read_plan
    from .planes.concord.threads import ThreadSettings, live_sessions
    from .server import request

    cfg = load_config(args.config)
    crypto, store, policy, plane = build(cfg)
    stats = store.stats()
    # What the box is actually running, asked without the daemon: the line is for the case
    # where nobody runs `hng doctor`, and `hng health` cannot see it (a proposal branch that
    # passes its own gates is a working gateway).
    served = inspect_checkout()
    drops_ttl = drops_ttl_seconds(cfg.get("drops"))
    drops = {**store.drop_counts(drops_ttl), "ttl_hours": drops_ttl / 3600}
    now = time.time()
    # Which channels want a thread to be its own session, and which thread sessions are live
    # right now. Read from the store, not the daemon, so the answer survives a daemon that is
    # down; a session that has gone quiet is *not* listed, which is what the age-out means
    # (and why this stays a read: the delete belongs to the write path).
    thread_settings = ThreadSettings.from_config((cfg.get("concord") or {}).get("threads"))
    thread_live = live_sessions(store.thread_sessions(), now=now, settings=thread_settings)
    relays, _ = relay_read_plan(cfg)
    # Kept, not read: retained for web-of-trust checks or as history. Listed apart from
    # the read set, never given a worker and never allowed to colour a verdict.
    kept = kept_relays(cfg)
    publish = [str(relay) for relay in (cfg.get("relays") or {}).get("publish") or []]
    # The outbound queue, in the same shape `hng health` reports: two commands that
    # disagree about whether a queue is draining is how a dead relay stays invisible.
    outbox = store.outbox_report(wrap_ttl_seconds(cfg.get("retry")),
                                 fallback_relays=publish)
    socket_path = Path(os.path.expanduser(
        os.path.expanduser(str(args.socket or cfg.get("socket") or default_socket_path()))))

    # The verdict comes from the running daemon, never from the store: relay_stats rows
    # are history (see health.py). A daemon that does not answer leaves the relays
    # "unknown", which is the truth, rather than borrowing the last stderr line of a
    # child process and calling it an error.
    frame: dict[str, Any] | None = None
    problem = "no socket"
    try:
        reply = asyncio.run(request(socket_path, {"op": "status"}))
        if reply.get("type") == "status":
            frame = reply
        else:
            problem = f"unexpected reply {reply.get('type')!r}"
    except (OSError, TimeoutError, ValueError) as exc:
        problem = str(exc) or exc.__class__.__name__

    verdicts = relay_verdicts(frame, relays=relays, now=now,
                              quiet_minutes=args.quiet_minutes)
    if frame is None:
        # No daemon, no verdict. The store row is printed as history so the operator
        # still has the last recorded counters without them pretending to be health.
        history = {str(row.get("relay")): row for row in stats["relays"]}
        verdicts = [
            replace(v, detail=f"{v.detail}; history: "
                              f"{_history_text(history.get(v.relay), now)}")
            for v in verdicts
        ]

    stale = stale_rows({"relay_stats": stats["relays"]},
                       set(relays) | set(publish) | {entry.url for entry in kept})
    menu = _menu_status(cfg, socket_path)
    counts = relay_counts(verdicts)

    if args.json:
        print(json.dumps({
            "identity": plane.me,
            "store": str(store.path),
            "checkout": served.as_dict(),
            "socket": str(socket_path),
            "daemon": frame is not None,
            "event_times": reports_event_times(frame),
            "rumors": stats["total"],
            "pending": stats["pending"],
            "blocked": stats["blocked"],
            "drops": drops,
            "threads": {**thread_settings.as_dict(),
                        "sessions": [session.as_dict() for session in thread_live]},
            "invites": stats["invites"],
            "invites_held": stats["invites_held"],
            "media": stats.get("media") or {},
            "wraps": store.wrap_counts(),
            "outbox": outbox,
            "menu": menu,
            "relays": [verdict.as_dict() for verdict in verdicts],
            "relays_counts": counts,
            # Deliberately not part of `relays`: kept for another purpose, never read.
            "kept": [entry.as_dict() for entry in kept],
            "not_in_config": stale,
            # The daemon's watcher, as it reports itself: absent from an older daemon, which
            # is why this is read from the frame rather than from config.
            "ngit_watch": (frame or {}).get("ngit_watch"),
        }, indent=2))
        return _status_exit(frame, verdicts, args)

    print(f"identity: {plane.me}")
    print(f"store:    {store.path}")
    print(served.status_line())
    print(f"rumors:   {stats['total']} ({stats['pending']} pending delivery, "
          f"{stats['blocked']} blocked)")
    print(f"drops:    {drops['total']} refused ({drops['live']} live, "
          f"{drops['expired']} expired; ttl {drops['ttl_hours']:.0f}h)")
    print(f"invites:  {stats['invites']} concord invite(s), {stats['invites_held']} held")
    for line in thread_lines(thread_settings, thread_live, now=now):
        print(line)
    media = stats.get("media") or {}
    print(f"media:    {media.get('attachments', 0)} attachment(s), "
          f"{media.get('cached', 0)} cached")
    for line in outbox_lines(outbox, now=now, indent=""):
        print(line)
    if menu:
        for line in _menu_lines(menu, now):
            print(line)
    if frame is None:
        print(f"daemon:   not running ({socket_path}: {problem})")
        print("relays:   (no live worker state; the daemon answers this question)")
    else:
        workers = len(frame.get("workers") or [])
        uptime = frame.get("uptime_s")
        ago = f", up {human_age(uptime)}" if uptime is not None else ""
        print(f"daemon:   up ({socket_path}, {workers} worker(s){ago})")
        print("relays:   (live worker state)")
        watch = frame.get("ngit_watch") or {}
        if watch.get("enabled"):
            due = [c for c in watch.get("channels") or [] if c.get("due_in_s") is not None]
            print(f"ngit:     watching {len(watch.get('targets') or [])} repo target(s) on "
                  f"{len(watch.get('relays') or [])} relay(s); "
                  f"{watch.get('passes', 0)} pass(es) woken"
                  # A comment carries no repository address: it is matched by its root, so
                  # this is the number that says the comment path can attribute anything.
                  + (f", {watch['roots']} comment root(s) known" if watch.get("roots") else "")
                  + (f", {len(due)} wake(s) due" if due else ""))
        elif watch.get("reason"):
            print(f"ngit:     not watching ({watch['reason']})")
    print(f"read set: {counts_text(counts)}")
    for line in render(verdicts):
        print(line)
    if kept:
        print("kept (not read, for another purpose):")
        width = max(len(entry.url) for entry in kept)
        for entry in kept:
            print(f"  {entry.url:<{width}}  {entry.why or 'kept, not read'}")
    if frame is not None and not reports_event_times(frame):
        print("note:     this daemon reports no per-worker event times "
              "(restart it for \"no events for Nm\" verdicts)")

    if stale:
        width = max(len(str(row.get("relay"))) for row in stale)
        print("not in config (history only, not read):")
        for row in stale:
            age = (human_age(now - row["last_event"]) if row.get("last_event") else "-")
            print(f"  {row['relay']:<{width}}  events={row['events']:<5} "
                  f"last event {age}{' ago' if age != '-' else ''}")

    extra = running_but_unconfigured(frame, set(relays) | set(publish))
    if extra:
        print("daemon still reads relays the config no longer lists (restart to apply):")
        for relay in extra:
            print(f"  {relay}")

    if args.verbose and frame is not None:
        print("diagnostics (child stderr, not a verdict):")
        for worker in frame.get("workers") or []:
            said = worker.get("last_stderr") or worker.get("last_error")
            if said:
                print(f"  {worker.get('relay')}  {said}")

    return _status_exit(frame, verdicts, args)


async def health_frame(cfg: dict[str, Any], socket_path: Path, *,
                       quiet_minutes: int | None = None,
                       pending_stale_minutes: int = DEFAULT_PENDING_STALE_MINUTES
                       ) -> dict[str, Any]:
    """The `health` frame: the daemon's own answer, or the store labelled as history.

    One implementation for `hng health` and the packaged app's status page, so the two
    cannot disagree about what the gateway is doing. With no daemon the frame is still
    produced — from the store, `daemon: false`, verdict `down`, and a note saying the
    counters are history rather than live state.
    """
    from .gateway import relay_read_plan
    from .server import request

    _crypto, store, _policy, plane = build(cfg)
    relays, _ = relay_read_plan(cfg)

    frame: dict[str, Any] | None = None
    problem: str | None = None
    try:
        reply = await request(socket_path, {
            "op": "health",
            "quiet_minutes": quiet_minutes,
            "pending_stale_minutes": pending_stale_minutes,
        })
        if reply.get("type") == "health":
            frame = reply
        elif reply.get("code") == "unsupported":
            problem = str(reply.get("error") or "this daemon has no health op")
        else:
            problem = (f"unexpected reply {reply.get('type')!r}"
                       + (f": {reply['error']}" if reply.get("error") else ""))
    except (OSError, TimeoutError, ValueError) as exc:
        problem = str(exc) or exc.__class__.__name__

    if frame is None:
        now = time.time()
        frame = health_report(
            planes=default_planes(
                marmot=(cfg.get("marmot") or {}).get("enabled") is True,
                iris=(cfg.get("iris") or {}).get("enabled") is True),
            plane_rows=store.plane_report(),
            verdicts=relay_verdicts(None, relays=relays, now=now,
                                    quiet_minutes=quiet_minutes),
            wraps=store.wrap_report_by_plane(),
            outbox=store.outbox_report(
                wrap_ttl_seconds(cfg.get("retry")),
                fallback_relays=(cfg.get("relays") or {}).get("publish") or ()),
            daemon=False,
            daemon_error=problem,
            identity=plane.me,
            socket_path=str(socket_path),
            now=now,
            pending_stale_minutes=pending_stale_minutes,
            notes=["plane counters are from the store: with no daemon they are "
                   "history, not live state"],
        )
    return frame


def cmd_health(args) -> int:
    """One call, one frame: what the gateway did per plane and what is degraded.

    The overnight narrative is generated from this, so it must not need a second
    command and must not be assembled from log lines. When the daemon is not running
    the answer is still produced — from the store, labelled history, and degraded.
    """
    cfg = load_config(args.config)
    socket_path = _expanded_socket(cfg, getattr(args, "socket", None))
    frame = asyncio.run(health_frame(cfg, socket_path, quiet_minutes=args.quiet_minutes,
                                     pending_stale_minutes=args.pending_stale_minutes))
    if args.json:
        print(json.dumps(frame, indent=2))
    else:
        for line in render_health(frame):
            print(line)
    if args.check and frame.get("verdict") != "ok":
        return 1
    return 0


def _expanded_socket(cfg: dict[str, Any], override: str | None) -> Path:
    """The daemon socket the config names, expanded the way the daemon expands it."""
    from .gateway import default_socket_path

    return Path(os.path.expanduser(
        os.path.expanduser(str(override or cfg.get("socket") or default_socket_path()))))


def cmd_web(args) -> int:
    """The packaged app's status and setup page over HTTP (see status_page.py).

    A separate process from the daemon on purpose: the daemon keeps its socket-only
    posture and this is the one listener, bound to loopback by default. When
    `HNG_WEB_PASSWORD` is set (the package passes Umbrel's per-install `APP_PASSWORD`)
    every route requires HTTP Basic auth, so the page is guarded by itself and not only
    by the app proxy in front of it; unset keeps a plain local `hng web` open.
    """
    import logging
    import signal

    from .status_page import ENV_WEB_PASSWORD, StatusServer, credentials_from_env, parse_listen

    configure_logging(verbose=getattr(args, "verbose", False))
    cfg = load_config(args.config)
    config_path = resolve_config_path(args.config)
    if config_path is None:
        print("no config found: pass --config or create config.yaml", file=sys.stderr)
        return 2
    socket_path = _expanded_socket(cfg, args.socket)
    try:
        host, port = parse_listen(args.listen)
    except ValueError as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        return 2
    username, web_password = credentials_from_env()
    if web_password is None and host not in ("127.0.0.1", "localhost", "::1"):
        print(f"warning: hng web is listening on {host} without a password; "
              f"set {ENV_WEB_PASSWORD} to require HTTP Basic auth", file=sys.stderr)
    hermes_home_text = str(getattr(args, "hermes_home", None)
                          or os.environ.get("HNG_HERMES_HOME") or "").strip()
    hermes_home = Path(os.path.expanduser(hermes_home_text)) if hermes_home_text else None

    async def provider() -> dict[str, Any]:
        return await health_frame(cfg, socket_path, quiet_minutes=args.quiet_minutes)

    server = StatusServer(provider, config_path=config_path, hermes_home=hermes_home,
                          host=host, port=port, username=username,
                          password=web_password)

    async def run() -> None:
        await server.start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass
        await stop.wait()
        logging.getLogger("hng").info("stop requested; shutting down")
        await server.stop()
        logging.shutdown()

    asyncio.run(run())
    return 0


def _history_text(row: dict[str, Any] | None, now: float) -> str:
    if not row:
        return "no row in the store"
    age = human_age(now - row["last_event"]) if row.get("last_event") else None
    return (f"events={row.get('events', 0)}, last event {age} ago" if age
            else f"events={row.get('events', 0)}, no event recorded")


def _status_exit(frame: dict[str, Any] | None, verdicts, args) -> int:
    if not getattr(args, "check", False):
        return 0
    return 1 if frame is None or any(v.severity == BAD for v in verdicts) else 0


def cmd_replay_skip(args) -> int:
    """Record a handover: the pending backlog was answered by the previous adapter."""
    cfg = load_config(args.config)
    _crypto, store, _policy, _plane = build(cfg)
    skipped = store.skip_pending()
    print(f"replay floor: {store.replay_floor()} "
          f"({skipped} pending message(s) marked delivered)")
    return 0


def cmd_recent(args) -> int:
    cfg = load_config(args.config)
    crypto, store, policy, plane = build(cfg)
    for row in reversed(store.recent(args.number)):
        direction = "out" if row["authority"] == "self" else "in "
        # The route column is the audit trail: on a reply, the provider/model the adapter says
        # the turn ran on. Names only — there is no credential in a row.
        route = row.get("route") or {}
        served = f"  [{route.get('provider')}/{route.get('model')}]" if route.get("model") else ""
        print(f"[{row['created_at']}] {direction} {row['sender'][:10]}… {row['reach']:<9} "
              f"{(row['content'] or '')[:90]}{served}")
    return 0


def _projects_line(project: Project) -> str:
    """Second line of a listing: the state of the checkout, then what drives its work."""
    state = project.config_error or project.problem or "ok"
    markers = ", ".join(m for m in ("git" if project.is_git else "",
                                    "AGENTS.md" if project.has_agents_md else "") if m)
    driven = f"project={project.project or '-'} board={project.board or '-'}"
    return f"{state}{' · ' + markers if markers else ''} · {driven}"


def cmd_projects(args) -> int:
    """The channel -> checkout map, and what each channel's work depends on.

    `--check` turns the map into a question: is the checkout there, is the project
    registered, does the board exist and is it bound to that project? A gap is reported
    per channel and the exit code says whether there was one -- never a crash, because a
    broken mapping must not stop the gateway reading messages.
    """
    cfg = load_config(args.config)
    mapping = ProjectMap.from_config(cfg.get("concord") or {})
    checking = bool(getattr(args, "check", False))
    if checking:
        registry = load_registry()
        rows = [(project, checks_for(project, registry)) for project in mapping.all()]
        if args.json:
            print(json.dumps([dict(project.as_dict(),
                                   checks=[check.as_dict() for check in checks])
                              for project, checks in rows], indent=2))
            return 1 if any(not check.ok for _, checks in rows for check in checks) else 0
        if not mapping:
            print("concord.projects is empty: no channel resolves to a checkout")
            return 0
        failed = 0
        for project, checks in rows:
            print(f"{project.channel}  ({project.community or 'any community'})  "
                  f"{project.path}")
            for check in checks:
                if not check.ok:
                    failed += 1
                print(f"  {check.name:<9}{'ok' if check.ok else 'MISSING':<9}{check.detail}")
        if failed:
            print(f"{failed} piece(s) missing across {len(mapping)} channel(s)")
        return 1 if failed else 0
    if args.json:
        print(json.dumps([project.as_dict() for project in mapping.all()], indent=2))
        return 0
    if not mapping:
        print("concord.projects is empty: no channel resolves to a checkout")
        return 0
    for project in mapping.all():
        print(f"{project.channel:<18} {(project.community[:12] or '(any)'):<14} "
              f"{project.name:<24} {project.path}")
        print(f"{'':<18} {_projects_line(project)}")
    return 0


def _held_concord_channels(cfg: dict[str, Any]) -> list[Any] | None:
    """The channels the stored Concord invites grant, or None when there is nothing to read.

    `hng profiles --check` has no live plane, so this reads the same grants the daemon's
    refresh unions from. None means "cannot say", which skips the existence check rather than
    refusing a route on a guess.
    """
    path = Path(os.path.expanduser(str(cfg.get("store") or "gateway.db")))
    if not path.exists():
        return None
    store = Store(path)
    try:
        rows = store.concord_invites(limit=50)
    finally:
        store.close()
    return channels_from_invites(rows) or None


def _menu_status(cfg: dict[str, Any], socket_path: Path) -> dict[str, Any] | None:
    """What Hermes last managed to write as this plane's command catalogue.

    ``None`` when there is nothing to say: the menu is not advertised and the plugin has
    never left a record, which is every deployment that does not use this feature. A record
    that exists is reported even when advertising is off, because a failed write is the
    failure nobody would otherwise see.
    """
    from .advertise import AdvertiseError, AdvertisementConfig, catalogue_report

    try:
        advert = AdvertisementConfig.from_config(cfg.get("advertise"), socket_path=socket_path)
    except AdvertiseError:
        return None
    report = catalogue_report(advert.catalogue_file)
    if not advert.publishes_commands and not report.get("status"):
        return None
    return report


def _menu_lines(menu: dict[str, Any], now: float) -> list[str]:
    """The `menu:` lines `hng status` prints: the file it reads and how the write went."""
    status = menu.get("status") or {}
    written = status.get("generated_at")
    age = f", written {human_age(now - int(written))} ago" if written else ""
    if menu.get("exists"):
        lines = [f"menu:     {menu.get('menu', 0)} command(s) from {menu['path']}{age}"]
    else:
        lines = [f"menu:     no catalogue at {menu['path']}"]
    if status and not status.get("ok"):
        lines.append(f"          the Hermes plugin's last write failed: "
                     f"{status.get('error') or 'no reason recorded'}")
    elif menu.get("error"):
        lines.append(f"          {menu['error']}")
    return lines


def _advertisement_rows(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """What the store says was last published, without creating a store that is not there."""
    configured = str(cfg.get("store") or "").strip()
    if not configured:
        return []
    path = Path(os.path.expanduser(configured))
    if not path.is_file():
        return []
    store = Store(path)
    try:
        return store.advertised_all()
    finally:
        store.close()


def _relay_line(name: str, word: str, error: str | None) -> str:
    return f"    {name}: {word}" + (f" ({error})" if error else "")


def cmd_profile(args) -> int:
    """Show or publish what this identity advertises to clients.

    Armada renders a bot's slash menu only from a kind-10304 manifest authored by a
    conversation member whose kind 0 says `bot: true`, so this is the whole discovery
    surface: the two events, built from the host catalogue, published and read back.
    """
    from dataclasses import replace

    from .advertise import (
        MANIFEST_KIND,
        MAX_RETRY_ATTEMPTS,
        PROFILE_KIND,
        AdvertiseError,
        AdvertisementConfig,
        Advertiser,
        CatalogueError,
        build_manifest,
        load_catalogue,
        resolve_relays,
    )
    from .gateway import default_socket_path
    from .publisher import is_already_held, make_publisher

    cfg = load_config(args.config)
    socket = Path(os.path.expanduser(
        str(args.socket or cfg.get("socket") or default_socket_path())))
    try:
        advert = AdvertisementConfig.from_config(cfg.get("advertise"), socket_path=socket)
    except AdvertiseError as exc:
        print(f"profile: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "catalogue", None):
        advert = replace(advert, catalogue_file=Path(os.path.expanduser(args.catalogue)))

    secret = secret_from(cfg)
    crypto = SdkCrypto(secret)
    me = crypto.our_pubkey()
    npub = npub_encode(me)

    if getattr(args, "profile_cmd", "show") == "show":
        catalogue: dict[str, Any] = {"path": str(advert.catalogue_file), "exists": False}
        try:
            commands, notes = load_catalogue(advert.catalogue_file)
        except CatalogueError as exc:
            catalogue["error"] = str(exc)
            notes = []
        else:
            catalogue.update(exists=True, menu=len(build_manifest(commands).content["commands"]),
                             warnings=notes)
        rows = _advertisement_rows(cfg)
        if args.json:
            print(json.dumps({"identity": npub, "advertise": {
                "enabled": advert.enabled, "targets": list(advert.targets),
                "profile": advert.profile, "catalogue": catalogue,
                "relays": list(advert.relays)}, "published": rows}, indent=2))
            return 0
        print(f"identity:  {npub}")
        if not advert.enabled:
            print("profile:   off")
        else:
            shown = ", ".join("kind 0" if kind == PROFILE_KIND else "kind 10304"
                              for kind in advert.targets)
            print(f"profile:   {shown}")
        if advert.publishes_profile:
            print(f"           name {(advert.profile or {}).get('name')!r}, bot true")
        print(f"catalogue: {catalogue['path']}")
        if catalogue.get("exists"):
            print(f"           {catalogue['menu']} command(s) in the menu")
        else:
            print(f"           {catalogue.get('error', 'missing')}")
        for warning in catalogue.get("warnings") or []:
            print(f"           {warning}")
        for row in rows:
            when = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(int(row["published_at"])))
            print(f"published: kind {row['kind']:<5} {row['event_id']}  {when}")
            for relay, reason in (row.get("refused") or {}).items():
                print(f"           refused by {relay}: {reason}")
            for relay, state in (row.get("retrying") or {}).items():
                # A rate limit is a condition: say when the retry is due rather than
                # leaving the relay looking like it refused the kind.
                due = max(0, int(state.get("next_at") or 0) - int(time.time()))
                print(f"           retrying {relay} in {human_age(due)}: {state.get('reason')} "
                      f"(attempt {state.get('attempts')}/{MAX_RETRY_ATTEMPTS})")
        if not rows and advert.enabled:
            print("published: nothing yet")
        return 0

    targets = advert.targets
    only = getattr(args, "only", None)
    if only == "profile":
        targets = tuple(kind for kind in targets if kind == PROFILE_KIND)
    elif only == "commands":
        targets = tuple(kind for kind in targets if kind == MANIFEST_KIND)
    if not targets:
        print("profile: nothing to publish; enable it with advertise.publish: true (or a list "
              "such as [commands]) in the config, or pass --only for a configured target",
              file=sys.stderr)
        return 2

    contents: dict[int, dict[str, Any]] = {}
    warnings: list[str] = []
    if PROFILE_KIND in targets:
        if not advert.profile:
            print("profile: advertise.name is required to publish the kind-0 profile",
                  file=sys.stderr)
            return 2
        contents[PROFILE_KIND] = advert.profile
    if MANIFEST_KIND in targets:
        try:
            commands, notes = load_catalogue(advert.catalogue_file)
        except CatalogueError as exc:
            print(f"profile: {exc}", file=sys.stderr)
            return 2
        manifest = build_manifest(commands)
        contents[MANIFEST_KIND] = manifest.content
        warnings = [*notes, *manifest.warnings]

    store_path = Path(os.path.expanduser(str(cfg.get("store") or "gateway.db")))
    if not store_path.exists():
        print(f"profile: no store at {store_path}; start the daemon once first",
              file=sys.stderr)
        return 2
    store = Store(store_path)
    publisher = make_publisher(cfg, secret)

    async def run() -> tuple[list[str], list[Any]]:
        try:
            relays = await resolve_relays((cfg.get("relays") or {}).get("publish") or [],
                                          advert.relays, me=me, secret=secret)
            advertiser = Advertiser(crypto=crypto, publisher=publisher, store=store,
                                    secret=secret)
            return relays, await advertiser.publish(contents, relays, force=args.force)
        finally:
            await publisher.aclose()

    try:
        relays, reports = asyncio.run(run())
    finally:
        store.close()

    if args.json:
        from . import advice

        print(json.dumps({"identity": npub, "relays": relays, "warnings": warnings,
                          "reports": [report.as_dict() for report in reports],
                          "next": advice.publish_next(reports)}, indent=2))
    else:
        print(f"identity:  {npub}")
        for warning in warnings:
            print(f"warning:   {warning}")
        for report in reports:
            print(f"kind {report.kind:<6} {report.status:<9} {report.event_id or '-'}")
            for relay, (ok_relay, error) in report.published.items():
                if relay in report.refused:
                    word = "refused"
                elif ok_relay:
                    word = "ok"
                elif is_already_held(error):
                    word = "held"
                else:
                    word = "failed"
                print(_relay_line(relay, word, error))
            for relay, state in report.retrying.items():
                due = max(0, int(state.get("next_at") or 0) - int(time.time()))
                print(f"    {relay}: retrying in {human_age(due)}, attempt "
                      f"{state.get('attempts')}/{MAX_RETRY_ATTEMPTS}: {state.get('reason')}")
            for relay, verdict in report.readback.items():
                print(f"    {relay}: {verdict}")
    ok = all(report.status != "failed" and not report.transient for report in reports)
    ok = ok and all(verdict == "retained"
                    for report in reports for verdict in report.readback.values())
    return 0 if ok else 1


def cmd_profiles(args) -> int:
    """Which Hermes profile each plane and channel runs as, and whether Hermes can run it.

    `hng profiles` prints the table. `--check` is the load gate: non-zero when a rule names a
    profile Hermes does not have (or one that opted out of the host gateway), an unknown plane,
    a duplicate channel rule, or a non-multiplexed Hermes -- the cases in which a routed turn
    would quietly run as the default profile. Warnings (a parked profile, an unset
    `gateway.multiplex_profiles`) are printed and do not fail the check: parking is temporary
    and the flag defaults on.
    """
    cfg = load_config(args.config)
    router = load_profiles(cfg)
    state = hermes_profile_state(cfg)
    known = _held_concord_channels(cfg) if router.channels else None

    if getattr(args, "check", False):
        problems = list(router.problems)
        if router.channels and known is None:
            # Not checked is not missing: an empty list would say "holds nothing", and every
            # channel rule would be reported stale on a host whose first invite has not landed.
            print("profiles: no stored Concord invite, so channel rules were not checked "
                  "against a channel list", file=sys.stderr)
        if known is not None:
            problems.extend(router.channel_problems(known))
        warnings = list(router.warnings)
        if args.json:
            print(json.dumps({"ok": not problems, "problems": problems, "warnings": warnings,
                              "configured": router.configured,
                              "multiplex": state.get("multiplex"),
                              "source": state.get("source")}, indent=2))
        else:
            for problem in problems:
                print(f"config: {problem}", file=sys.stderr)
            for warning in warnings:
                print(f"warning: {warning}", file=sys.stderr)
            if not problems and not router.configured:
                print("profiles is not configured: every turn runs as the gateway's own profile")
            elif not problems:
                print("profiles are usable: every route names a profile Hermes can run a "
                      "turn as")
        return 1 if problems else 0

    if args.json:
        print(json.dumps(router.as_dict(), indent=2))
        return 0 if (not router.configured or router.usable) else 1
    for line in router.describe():
        print(line)
    return 0 if (not router.configured or router.usable) else 1


def _plane_for(cfg: dict[str, Any], conversation: str, explicit: str) -> tuple[str, str]:
    """The plane a conversation belongs to, and how that was decided.

    Asked for, then read from the shape (`concord:` is unambiguous), then from the store's own
    rows. A DM peer can have rows on two planes and a Marmot group id is a hex string like any
    peer key, so evidence beats shape and an ambiguity is reported rather than resolved by a
    guess: a route applied to the wrong plane is a turn under the wrong identity.
    """
    chosen = (explicit or "").strip().lower()
    if chosen:
        return chosen, "asked for with --plane"
    if conversation.strip().lower().startswith("concord:"):
        return "concord", "the conversation's shape"
    if conversation.strip().lower().startswith("iris:"):
        return "iris", "the conversation's shape"
    path = Path(os.path.expanduser(str(cfg.get("store") or "gateway.db")))
    if not path.exists():
        return "", "unknown (no store to read)"
    store = Store(path)
    try:
        planes = store.planes_for_conversation(conversation)
    finally:
        store.close()
    if len(planes) == 1:
        return planes[0], "the store"
    if not planes:
        return "", "unknown (the store has never seen it)"
    return "", f"ambiguous ({', '.join(planes)} hold it); pass --plane"


def _config_path(explicit: str | None = None) -> Path | None:
    """The file `load_config` would read, for a caller that needs to name it.

    `hng route` hands it to the model-route block, whose key lookup defaults to a `.env` beside
    the config. The search order is `load_config`'s, so the two cannot disagree about which
    file is in force.
    """
    for candidate in (explicit, os.environ.get("HNG_CONFIG"), str(DEFAULT_CONFIG),
                      str(Path.home() / ".config/hermes-nostr-gateway/config.yaml")):
        if candidate and Path(candidate).exists():
            return Path(candidate)
    return None


def _model_route_lines(cfg: dict[str, Any], config_path: Any, plane: str,
                       conversation: str, project: str = "") -> list[str]:
    """The model route for one conversation, when model routing is in this build.

    Model routing is its own block with its own card (`pr/route-model`): it decides provider,
    model and credential where this decides identity. It is imported rather than assumed, so
    `hng route` works in a build that has one and not the other and prints both when it has
    both -- which is the point of one verb. `project` is the conversation's project, when the
    caller could resolve one, so a project rule is printed as the winner rather than hidden
    behind the plane's route.
    """
    try:
        routing = importlib.import_module(f"{__package__}.routing")
    except ImportError:
        return []
    if not cfg.get("routing"):
        return []
    try:
        router = routing.Router.from_config(cfg.get("routing"), config_path=config_path)
        resolution = router.resolve(plane, conversation, project=project)
        data = resolution.as_dict()
    except Exception as exc:  # noqa: BLE001 - an older module must not break `hng route`
        return [f"  model      unavailable ({type(exc).__name__}: {exc})"[:200]]
    if data.get("error"):
        return [f"  model      UNRESOLVED {data['error']}: {data.get('detail', '')}"[:200]]
    detail = data.get("why", "")
    rule = data.get("rule", "none")
    return [f"  model      {data.get('provider', '')}/{data.get('model', '')}"
            f"  ({rule}{f': {detail}' if detail else ''})"]


def _model_route_check(cfg: dict[str, Any], config_path: Any) -> list[str] | None:
    """Problems in the model-routing block, or None when this build has no such block.

    The same import-not-assume rule as `_model_route_lines`: a build with profiles and no
    routing must check cleanly, and a build with both must refuse to start on either.
    """
    try:
        routing = importlib.import_module(f"{__package__}.routing")
    except ImportError:
        return None
    if not cfg.get("routing"):
        return []
    try:
        router = routing.Router.from_config(cfg.get("routing"), config_path=config_path)
    except Exception as exc:  # noqa: BLE001 - a bad block is a problem, not a crash
        return [f"routing: {type(exc).__name__}: {exc}"[:200]]
    problems = list(router.problems)
    if router.channels:
        known = _held_concord_channels(cfg)
        if known is not None:
            problems.extend(router.channel_problems(known))
    return problems


def cmd_route(args) -> int:
    """Which profile, provider, model and key a conversation's turn uses, and which rule won.

    One verb over two blocks: `profiles` decides the identity a turn runs as, `routing`
    decides the model and credential it asks for. Either can be absent, so each prints only
    when it is configured — and `--check` is one load gate over both, because a turn on an
    identity or a model nobody chose is the failure both blocks exist to prevent.
    """
    cfg = load_config(args.config)
    config_path = resolve_config_path(args.config)
    profiles = load_profiles(cfg)
    routing_error = ""
    try:
        # Imported, not assumed: a build with profiles and no routing must still answer.
        routing_module = importlib.import_module(f"{__package__}.routing")
    except ImportError:
        routing_module = None
    try:
        routing = (routing_module.Router.from_config(cfg.get("routing"), config_path=config_path)
                   if routing_module is not None else None)
    except (RoutingConfigError, getattr(routing_module, "RoutingConfigError", RoutingConfigError)) as exc:
        routing, routing_error = None, str(exc)
    conversation = (args.conversation or "").strip()
    plane, how = _plane_for(cfg, conversation, args.plane)
    known = _held_concord_channels(cfg)
    wants_json = getattr(args, "json", False)
    # A project rule is keyed on the project `concord.projects` maps the conversation's
    # channel to, so that map is read once here and handed to both halves of the answer.
    projects = ProjectMap.from_config(cfg.get("concord"))
    project = (project_for_conversation(conversation, projects, known or ())
               if plane == "concord" else "")
    declared_projects = [entry.project for entry in projects.all() if entry.project]

    if args.check:
        status = 0
        problems = list(profiles.problems)
        profiles_unchecked = bool(profiles.channels) and known is None
        if profiles_unchecked:
            print("profiles: no stored Concord invite, so channel rules were not checked "
                  "against a channel list", file=sys.stderr)
        elif known is not None:
            problems.extend(profiles.channel_problems(known))
        for problem in problems:
            print(f"config: {problem}", file=sys.stderr)
        for warning in profiles.warnings:
            print(f"warning: {warning}", file=sys.stderr)
        if problems:
            status = 1

        if routing is None:
            print(f"config: routing: {routing_error}", file=sys.stderr)
            status = 1
        elif not getattr(routing, "configured", True):
            if not profiles.configured:
                print("routing is not configured: every turn uses the agent's own model and "
                      "credential")
        else:
            routing_problems = list(routing.problems)
            routing_unchecked = bool(routing.channels) and known is None
            if routing_unchecked:
                print("routing: no stored Concord invite, so channel rules were not checked "
                      "against a channel list", file=sys.stderr)
            elif known is not None:
                routing_problems.extend(routing.channel_problems(known))
            # Project rules are checked against the mapping, which needs no live plane: a
            # rule keyed on a project no channel declares can never win.
            if routing.projects:
                routing_problems.extend(routing.project_problems(declared_projects))
            for problem in routing_problems:
                print(f"config: {problem}", file=sys.stderr)
            if routing_problems:
                status = 1
            elif not wants_json:
                also = "" if routing_unchecked else (
                    ", and every channel rule names a channel this gateway holds")
                if routing.projects:
                    also += (", and every project rule names a project concord.projects "
                             "maps a channel to")
                print(f"routing loads: every rule names a model in routing.models{also}")

        if wants_json:
            print(json.dumps({"ok": status == 0, "problems": problems,
                              "profiles": {"configured": profiles.configured,
                                           "warnings": list(profiles.warnings)},
                              "routing": {"configured": routing.configured,
                                          "problems": list(routing.problems),
                                          "env_file": routing.env_file}}, indent=2))
        return status

    if not conversation:
        if wants_json:
            table = {"profiles": profiles.as_dict()}
            if routing is None:
                table["routing"] = {"configured": True, "problems": [routing_error]}
            elif getattr(routing, "configured", True):
                table["routing"] = _routing_table(routing)
            print(json.dumps(table, indent=2))
            return 0 if ((routing is None or not getattr(routing, 'configured', True)
                         or routing.usable)
                         and (not profiles.configured or profiles.usable)) else 1
        if profiles.configured or profiles.default:
            print("profiles")
            for line in profiles.describe():
                print(line)
        if routing is None:
            print(f"model      unavailable ({routing_error})")
        elif getattr(routing, "configured", True):
            print("model")
            for line in routing.describe():
                print(line)
        if not profiles.configured and not routing.configured:
            print("neither profiles nor routing is configured: every turn uses the agent's own "
                  "profile, model and credential")
        return 0 if (routing is not None and (not routing.configured or routing.usable)
                     and (not profiles.configured or profiles.usable)) else 1

    profile_route = profiles.resolve(plane, conversation,
                                     known_channels=known if plane == "concord" else None)
    model_route = (routing.resolve(plane, conversation, known_channels=known, project=project)
                   if routing is not None and getattr(routing, "configured", True) else None)
    # With no plane in hand, a plane rule may be exactly what decides this conversation, and
    # printing `profiles.default` would answer a question that was not decidable.
    undecided = (profile_route.ok and not plane and bool(profiles.planes)
                 and profile_route.rule == "default")

    model_lines = _model_route_lines(cfg, config_path, plane, conversation, project)
    if wants_json:
        data = {**profile_route.as_dict(), "conversation": conversation, "plane": plane,
                "plane_from": how, "model": model_lines}
        if undecided:
            data.update(error="plane_unknown", ok=False, detail=how)
        print(json.dumps(data, indent=2))
        return 1 if (undecided or not profile_route.ok) else 0

    print(f"{conversation}  ({plane or 'unknown plane'}; {how})")
    if undecided:
        print(f"  profile    UNRESOLVED plane_unknown: {how}; "
              f"profiles.planes.{'/'.join(sorted(profiles.planes))} may decide it")
    elif profile_route.error:
        print(f"  profile    UNRESOLVED {profile_route.error}: {profile_route.detail}")
        if profile_route.why:
            print(f"  rule       {profile_route.why}")
    else:
        home = profiles.homes.get(profile_route.profile) if profiles.configured else None
        print(f"  profile    {profile_route.profile or '(not routed: profiles is not configured)'}")
        if home is not None:
            print(f"  home       {home.path}")
        print(f"  rule       {profile_route.why}")

    for line in model_lines:
        print(line)
    if model_route is not None and model_route.error:
        print(f"  model      UNRESOLVED {model_route.error}: {model_route.detail}")
        if model_route.why:
            print(f"  model rule {model_route.why}")
    return 1 if (undecided or not profile_route.ok
                 or (model_route is not None and model_route.error)) else 0


def _routing_table(router: Router) -> dict[str, Any]:
    """The table as data: every rule, with whether its key can be read. Never a value."""
    def rule(route: Route) -> dict[str, Any]:
        return {**route.as_dict(), "key_present": route.key_available()}

    return {
        "configured": router.configured,
        "usable": router.usable,
        "problems": list(router.problems),
        "env_file": router.env_file,
        "default": rule(router.default) if router.default else None,
        "planes": {plane: rule(r) for plane, r in router.planes.items()},
        "projects": [{"project": p.project, "origin": p.origin, **rule(p.route)}
                     for p in router.projects],
        "channels": [{"community": c.community, "channel": c.channel,
                      "origin": c.origin, **rule(c.route)} for c in router.channels],
    }
def read_relays(cfg: dict[str, Any]) -> list[str]:
    """`relays.read` as plain URLs: the default read set for the PR half of the bridge."""
    out: list[str] = []
    for entry in (cfg.get("relays") or {}).get("read") or []:
        url = entry.get("url") if isinstance(entry, dict) else entry
        if url:
            out.append(str(url))
    return out


def cmd_ngit(args) -> int:
    """The ngit bridge: one sync pass, one verdict reconcile, one answer to a held issue or
    PR, one merge check."""
    cfg = load_config(args.config)
    if args.ngit_cmd == "answer":
        return cmd_ngit_answer(cfg, args)
    if args.ngit_cmd == "merge-check":
        return cmd_ngit_merge(cfg, args)
    if args.ngit_cmd == "reconcile":
        return cmd_ngit_reconcile(cfg, args)
    if args.ngit_cmd == "audit":
        return cmd_ngit_audit(cfg, args)
    if args.ngit_cmd == "applied":
        return cmd_ngit_applied(cfg, args)
    if args.ngit_cmd == "closed":
        return cmd_ngit_closed(cfg, args)
    if args.ngit_cmd == "resolved":
        return cmd_ngit_resolved(cfg, args)
    if args.ngit_cmd == "link":
        return cmd_ngit_link(cfg, args)
    return cmd_ngit_sync(cfg, args)


def cmd_ngit_merge(cfg: dict[str, Any], args) -> int:
    """Would a merge of this PR land a card that is still running? See `ngit_merge`.

    The same answer `scripts/merge_pr.sh` acts on, exposed so an operator can ask without
    applying anything: 0 allowed, 7 refused (the card is named), 3 the box cannot answer.
    """
    from . import ngit_merge

    return ngit_merge.run(cfg, args.pr, cards=args.card, repo=args.repo or "",
                          board=args.board or "", as_json=args.json)


class _PassRefused(Exception):
    """A bridge command cannot start: the reason to print, and the exit code to print it with."""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


def _ngit_pass(cfg: dict[str, Any], args, *, reader: bool = False):
    """Wire one bridge command: the board, the `Sync`, and what could not be announced.

    `ngit sync` and `ngit reconcile` start here, so one configuration decides the target,
    the board and the relay set for both. Everything that identifies this box comes from
    configuration: the conversation names the channel, `concord.projects` resolves it to a
    checkout and a board, `ngit.assignee` says who a ready task is dispatched to, and the
    control pane says whose issue is work.

    `reader` wires the verdict reader even when the deployment publishes no labels:
    `reconcile` exists to read a verdict, so it needs one where a sync would not. Raising
    `_PassRefused` rather than printing keeps the refusal in one place per command.
    """
    from dataclasses import replace

    from . import ngit as bridge
    from . import ngit_config, ngit_pass
    from . import ngit_labels as labels
    from . import ngit_verdict as verdicts_mod
    from .gateway import default_socket_path
    from .kanban import Anchor, Board, BoardError
    from .projects import hermes_home

    # Configuration first: a missing assignee, an unmapped channel or a board that is not
    # there is the operator's to fix and does not depend on what this host has installed,
    # so it is refused before the host is read at all -- exit 2, and nothing touched.
    ngit_cfg = ngit_config.BridgeConfig.from_config(cfg.get("ngit"))
    assignee = str(args.assignee or ngit_cfg.assignee or "").strip()
    if not assignee:
        raise _PassRefused("set ngit.assignee (the profile a ready task is dispatched to) "
                           "or pass --assignee")
    try:
        repository_name = str(getattr(args, "repository", "") or "").strip()
        if repository_name:
            target = bridge.resolve_repository(cfg, name=repository_name)
        else:
            target = bridge.resolve_target(cfg, channel=args.channel, repo=args.repo,
                                           board=args.board)
    except bridge.NgitError as exc:
        raise _PassRefused(str(exc)) from exc
    home = hermes_home()
    try:
        board = Board(bridge.board_path(target.board, home=home))
    except BoardError as exc:
        raise _PassRefused(str(exc)) from exc

    # The dependency, once the configuration is known to be usable: a missing or old
    # `ngit` is a preflight failure with a version to install, not a surprise in a cron
    # log at 03:00, and it still comes before any pass work.
    try:
        bridge.require_ngit()
    except bridge.NgitError as exc:
        board.close()
        raise _PassRefused(str(exc)) from exc

    try:
        checkout = bridge.Ngit(target.repo)
        repository = checkout.repository()
        target = replace(target, address=repository.address,
                         default_branch=bridge.default_branch(target.repo))

        anchor = Anchor.for_board(home, target.board)
        crypto, store, _policy, _plane = build(cfg)
    except Exception:
        board.close()
        raise
    # The allowlists come from configuration, and the repository's own announcement adds
    # its maintainers. Both are normalised to npub/hex by BridgeConfig; dedupe on the
    # read so a key named in both places is not a second entry. A verdict is inherited from
    # the maintainers -- whoever may push to a repository owns its PRs' word too -- and
    # `ngit.reviewers` adds the keys that are not maintainers, so the label filter, `Sync`
    # and the merge guard all read one resolved list.
    maintainers = tuple(dict.fromkeys((*ngit_cfg.maintainers, *repository.maintainers)))
    reviewers = review_allowlist(ngit_cfg, maintainers)
    # The roles are narrower on purpose: a bot a comment can be addressed to is a configured
    # key, and a maintainer is a reviewer whose verdict counts, not a second review bot.
    review_roles = reviewer_keys(ngit_cfg)
    ngit_cfg = replace(ngit_cfg, assignee=assignee, maintainers=maintainers,
                       reviewers=reviewers)
    prs = None
    labeler = None
    state = None
    verdicts = None
    note = ""
    relays: tuple[str, ...] = ()
    if target.address:
        # An explicit `ngit.relays` is the operator's choice; otherwise the repository
        # announcement's own relay hints, then the gateway's read set, which is where a
        # repo that predates the hints still publishes.
        relays = ngit_cfg.relays or tuple(dict.fromkeys(
            (*repository.relays, *read_relays(cfg))))[:8]
    if ngit_cfg.prs:
        if not target.address:
            note = "this checkout has no NIP-34 address: PRs are not announced"
        elif not relays:
            note = "no relays to read PRs from (ngit.relays or relays.read): " \
                   "PRs are not announced"
        else:
            prs = bridge.RelayPrs(relays, target.address, secret=secret_from(cfg),
                                  maintainers=maintainers)
            if ngit_cfg.verdicts:
                # The review role's own key, and the same relay set the pass reads the PR
                # from: a verdict published anywhere else is not on the PR.
                review_secret, why = review_secret_from(cfg, ngit_cfg)
                if review_secret:
                    verdicts = verdicts_mod.VerdictPublisher(
                        relays, secret=review_secret, publish_labels=ngit_cfg.labels)
                elif why:
                    note = "; ".join(filter(None, [note, f"verdicts: {why}"]))
    # One reader serves four jobs -- PR labels, a reconcile's verdict, issue labels and
    # comment mentions -- so it is built whenever any of them needs a relay, not only when
    # PRs are announced. `reader` is the reconcile path: it reads a verdict to apply one
    # even when this deployment publishes no labels at all.
    if target.address and relays and (ngit_cfg.labels or ngit_cfg.mentions
                                      or ngit_cfg.ready_label or ngit_cfg.prs or reader):
        state = bridge.RelayLabels(relays, target.address, secret=secret_from(cfg),
                                   reviewers=reviewers)
        if ngit_cfg.labels:
            # One reader, one publisher for the *queue* words, the same relay set: the pass
            # reads the verdict and the live labels from where it publishes them, so a
            # retraction and the state it corrects cannot come from different views. The
            # verdict words are signed by the review publisher above, with the review key.
            labeler = labels.LabelPublisher(relays, secret=secret_from(cfg))
    if ngit_cfg.ready_label and state is None:
        note = "; ".join(filter(None, [note,
                                       f"no relays to read the `{ngit_cfg.ready_label}` label "
                                       "from: issues will not be queued"]))
    if ngit_cfg.mentions and state is None:
        note = "; ".join(filter(None, [note,
                                       "no relays to read comments from: mentions are not "
                                       "answered"]))
    # A reply is published by the worker that writes it, as the gateway's own identity: the
    # absolute path travels in the task body so a worktree's shell reads the same file.
    reply_secret = ngit_cfg.reply_secret_file
    if not reply_secret:
        identity = cfg.get("identity") if isinstance(cfg.get("identity"), dict) else {}
        reply_secret = str(identity.get("secret_file") or "").strip()
    if reply_secret:
        reply_secret = os.path.abspath(os.path.expanduser(reply_secret))
    ngit_cfg = replace(ngit_cfg, reply_secret_file=reply_secret)
    # Every identity a comment can be addressed to. The gateway's own key is first, and the
    # bots come from the keys config already names -- the review role through the same
    # reviewer derivation the verdict gate uses, the Deps Bot through `deps.signer`. A plane
    # does not keep its own list: it resolves against this one.
    roles = roles_from_config(cfg, self_npub=crypto.our_pubkey(), reviewers=review_roles)
    # The pass may write one thing about a merge it did not make: the record that resolves
    # the issue a card came from, when the merge was made off-box (GitWorkshop's button) and
    # nothing here published one. It is signed by the gateway identity, which is a maintainer
    # -- otherwise the bridge would not read its own record back, and publishing would only
    # add an event nobody accepts.
    resolver = None
    if target.address and relays:
        gateway = as_hex(crypto.our_pubkey())
        if gateway and gateway in {as_hex(who) for who in maintainers if str(who or "").strip()}:
            resolver = _resolved_publisher(
                repo=target.repo, address=target.address, relays=relays,
                hint=repository.relays[0] if repository.relays else "",
                secret=secret_from(cfg), maintainers=maintainers)
    notifier = bridge.DaemonNotifier(
        os.path.expanduser(str(getattr(args, "socket", None) or cfg.get("socket")
                              or default_socket_path())))
    preview_manager = None
    preview_cfg = ngit_config.preview_for(ngit_cfg, target)
    if preview_cfg is not None:
        from . import previews as previews_mod

        preview_manager = previews_mod.PreviewManager(
            store=store, repo_key=target.key, repo_path=target.repo, config=preview_cfg,
            root=previews_mod.previews_root(ngit_cfg.previews_root), board=board,
            pr_comment=_preview_commenter(cfg, target, ngit_cfg, relays=relays))
    sync = ngit_pass.Sync(
        store=store, board=board, control=ControlConfig.from_config(cfg.get("control")),
        config=ngit_cfg, target=target,
        issues=checkout.issues, detail=checkout.detail,
        prs=prs.events if prs is not None else None,
        statuses=prs.statuses if prs is not None else None,
        sweep=prs.sweep if prs is not None else None,
        notify=notifier, anchor=anchor, labels=labeler, state=state,
        self_npub=crypto.our_pubkey(), verdicts=verdicts, resolver=resolver, roles=roles,
        previews=preview_manager)
    return board, sync, note


def _ngit_command(cfg: dict[str, Any], args, work) -> int:
    """Run one wired bridge command and print what it did; exit 1 on any error it reported."""
    from . import advice

    try:
        board, sync, note = _ngit_pass(cfg, args, reader=args.ngit_cmd == "reconcile")
    except _PassRefused as exc:
        print(f"ngit: {exc}", file=sys.stderr)
        return exc.code
    try:
        report = work(sync)
    finally:
        board.close()
    if note:
        report.notes.append(note)
    if args.json:
        # `next` is attached here rather than in `ngit_report.Report`: the bridge's record is what
        # happened, and turning it into an instruction is this layer's job.
        payload = report.as_dict()
        payload["next"] = advice.pass_next(report)
        print(json.dumps(payload, indent=2))
    else:
        for line in report.lines():
            print(line)
    return 1 if report.errors else 0


def cmd_ngit_sync(cfg: dict[str, Any], args) -> int:
    """One pass over a channel's repo: issues become work, PR news goes to the channel."""

    def work(sync):
        return sync.run(since=args.since, recreate=args.recreate, dry_run=args.dry_run)

    return _ngit_command(cfg, args, work)


def cmd_ngit_reconcile(cfg: dict[str, Any], args) -> int:
    """Apply a verdict the pass's cursor has gone past to the card parked on it.

    The heal for cards parked before the bridge applied verdicts: the pass that reads a
    verdict only sees what the poll carries, so a verdict already consumed is never read
    again. This reads it from the PR root by the card, decides the same transition the pass
    would have, and writes it -- `approved` finishes the card, `changes-requested` queues the
    fix card its verdict asks for, and a verdict a newer tip has superseded puts the card back
    in the review queue. Idempotent: an approval leaves `done`, a superseded verdict leaves
    `ready`, and a changes request leaves the card parked on a fix card the next run finds.
    `--dry-run` names every card it would move, and why, writing nothing.
    """
    if args.dry_run:
        return _ngit_command(cfg, args, lambda sync: sync.reconcile(dry_run=True))
    return _ngit_command(cfg, args, lambda sync: sync.reconcile())


def cmd_ngit_audit(cfg: dict[str, Any], args) -> int:
    """Every open PR root on a channel's relays, marked linked, folded, skipped or unlinked.

    The check the pass cannot make about itself: a pass only reads what arrived after its
    cursor, so a root it passed over left no evidence anywhere. Read-only, and an audit with
    an unlinked root exits 1 -- a PR a client shows open and the bridge cannot account for is
    the bug this command exists to find.

    `--all` audits every channel `concord.projects` maps, one report per channel.
    """
    from . import ngit as bridge
    from . import ngit_config
    from .projects import ProjectMap

    entries: list[tuple[str, dict[str, Any]]] = []
    if args.all:
        channels = [project.channel
                    for project in ProjectMap.from_config(cfg.get("concord")).all()
                    if project.ok and project.board]
        repositories = [item.name for item in
                        ngit_config.BridgeConfig.from_config(cfg.get("ngit")).repositories]
        if not channels and not repositories:
            print("ngit: no concord.projects entry maps a channel to a checkout, and no"
                  " ngit.repositories entry names one", file=sys.stderr)
            return 2
        entries = [(channel, {"channel": channel}) for channel in channels]
        entries += [(f"repo:{name}", {"repository": name}) for name in repositories]
    elif args.repository:
        entries = [(f"repo:{args.repository}", {"repository": args.repository})]
    elif args.channel:
        entries = [(args.channel, {"channel": args.channel})]
    else:
        print("ngit: --channel, --repository or --all is required", file=sys.stderr)
        return 2
    code = 0
    reports: list[bridge.AuditReport] = []
    for label, ref in entries:
        run_args = argparse.Namespace(**{**vars(args), "channel": None, "repository": None,
                                         **ref})
        try:
            board, sync, note = _ngit_pass(cfg, run_args)
        except _PassRefused as exc:
            print(f"ngit: {exc}", file=sys.stderr)
            code = max(code, exc.code)
            continue
        except bridge.NgitError as exc:
            print(f"ngit: {label}: {exc}", file=sys.stderr)
            code = max(code, 2)
            continue
        try:
            if sync.prs is None:
                print(f"ngit: {label}: "
                      + (note or "no PR source configured, so there is nothing to audit"),
                      file=sys.stderr)
                code = max(code, 2)
                continue
            report = sync.audit(since=args.since)
        except bridge.NgitError as exc:
            print(f"ngit: {label}: {exc}", file=sys.stderr)
            code = max(code, 2)
            continue
        finally:
            board.close()
        if note:
            report.notes.append(note)
        reports.append(report)
        if report.unlinked or report.errors:
            code = 1
    if args.json:
        payload = (reports[0].as_dict() if len(reports) == 1
                   else [report.as_dict() for report in reports])
        print(json.dumps(payload, indent=2))
    else:
        for number, report in enumerate(reports):
            if number:
                print()
            for line in report.lines():
                print(line)
    return code


def cmd_ngit_answer(cfg: dict[str, Any], args) -> int:
    """A yes or a no for an issue held for a human: the decision, recorded on the task."""
    from . import ngit as bridge

    crypto, store, _policy, _plane = build(cfg)
    try:
        result = bridge.answer(
            store, ControlConfig.from_config(cfg.get("control")), ref=args.ref,
            yes=bool(args.yes), by=args.by, reason=args.reason or "")
    except bridge.NgitError as exc:
        print(f"ngit: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    elif result.get("changed"):
        print(f"{result['task']}: {result['status']} ({result['issue']} by {result['by']})")
    else:
        print(f"{result['task']}: unchanged ({result.get('note') or result['status']})")
    return 0


def _status_secret(cfg: dict[str, Any], args) -> str:
    """The key the status is signed with: `--nsec-file`, else the gateway's own identity.

    A merge is a maintainer's act, and the record has to be attributable to whoever did it.
    The default is the identity every other write on this host uses, so `merge_pr.sh` needs
    no key of its own -- and a maintainer whose key is not the gateway's names their file.
    """
    path = str(getattr(args, "nsec_file", "") or "").strip()
    if path:
        location = os.path.expanduser(path)
        return _checked_secret(read_secret_file(location), f"nsec file {location}")
    return secret_from(cfg)


def _status_context(cfg: dict[str, Any], args, repo: Path) -> tuple[str, str, Any,
                                                                   tuple[str, ...], str]:
    """The key, its pubkey, the repository and the relay set a status is published with.

    `hng ngit applied`, `closed` and `resolved` share this so the record that resolves an
    issue is signed and addressed exactly like the record that applies its PR: the same
    `--nsec-file` (else the gateway identity), the same repository announcement, and the
    same read set -- `ngit.relays` when the operator named one, otherwise the
    announcement's hints and the gateway's read relays.
    """
    from . import ngit as bridge
    from . import ngit_config, pr_status

    secret = _status_secret(cfg, args)
    signer = pr_status.signer_pubkey(secret)
    repository = bridge.Ngit(repo).repository()
    if not repository.address:
        raise bridge.NgitError(
            f"{repo} has no NIP-34 address (ngit repo --json named no coordinate):"
            " there is no repository to publish a status against")
    ngit_cfg = ngit_config.BridgeConfig.from_config(cfg.get("ngit"))
    relays = tuple(ngit_cfg.relays or ())
    if not relays:
        relays = tuple(dict.fromkeys((*repository.relays, *read_relays(cfg))))[:8]
    hint = repository.relays[0] if repository.relays else ""
    return secret, signer, repository, relays, hint


def _publish_pr_status(cfg: dict[str, Any], args, *, kind: str) -> int:
    """Publish the status record for one proposal: `applied` or `closed`.

    Both commands exist because the two readers of a NIP-34 repository disagree about what
    a hand-published status looks like. `merge_from_event` needs the root `e` and a commit
    tag; `RelayPrs.events` filters by the repository's `a` coordinate. One builder emits
    both (`pr_status`), and this is where the checkout, the key and the relay set are
    resolved for it -- the same set the bridge reads, so a status that lands is a status
    the bridge sees.
    """
    from . import ngit as bridge
    from . import ngit_fold, pr_status

    repo = Path(os.path.expanduser(str(args.repo or os.getcwd())))
    label = "applied-record" if kind == "applied" else "close-record"
    try:
        secret, signer, repository, relays, hint = _status_context(cfg, args, repo)
        detail = pr_status.pr_detail(repo, args.pr)
        pr_id = ngit_fold.event_hex(str(detail.get("id") or ""))
        if not pr_id:
            raise bridge.NgitError(f"ngit pr view {args.pr} named no event id")
        authors = [key for key in (as_hex(str(detail.get("author") or "")), signer) if key]
        if kind == "applied":
            commit = pr_status.full_commit(args.commit)
            event = pr_status.applied_event(
                pr_id=pr_id, address=repository.address, merge_commit=commit,
                root_commit=pr_status.root_commit(repo), authors=authors, relay_hint=hint)
        else:
            commit = ""
            event = pr_status.closed_event(
                pr_id=pr_id, address=repository.address, reason=args.reason or "",
                authors=authors, relay_hint=hint)
    except bridge.NgitError as exc:
        print(f"ngit {kind}: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "dry_run", False):
        # The operator's look before the send: the event exactly as it would be published.
        print(json.dumps(event, indent=2))
        return 0
    try:
        published = pr_status.publish_status(event, relays, secret)
    except bridge.NgitError as exc:
        print(f"ngit {kind}: {exc}", file=sys.stderr)
        return 1
    if not published.ok:
        print(f"{label} FAILED {pr_id[:8]}: {published.line()}", file=sys.stderr)
        return 1
    how = f" -> {commit}" if commit else ""
    print(f"{label} {pr_id[:8]}{how} | {published.line()}")
    return 0


def cmd_ngit_applied(cfg: dict[str, Any], args) -> int:
    """The kind-1631 that makes an applied PR read `applied` (and releases a board guard)."""
    return _publish_pr_status(cfg, args, kind="applied")


def cmd_ngit_closed(cfg: dict[str, Any], args) -> int:
    """The kind-1632 that closes a proposal -- with the `a` tag a repository reader filters on."""
    return _publish_pr_status(cfg, args, kind="closed")


def _link_detail(link: dict[str, Any] | None) -> dict[str, Any]:
    """The note a link row carries, as a dict; {} when it carries none or cannot be read."""
    try:
        note = json.loads(str((link or {}).get("detail") or "{}"))
    except ValueError:
        return {}
    return note if isinstance(note, dict) else {}


def _issue_author(repo: Path, issue_id: str) -> str:
    """The issue's author (npub), best effort, from `ngit issue view`.

    A `p` tag naming the issue's author is worth having and not worth failing a merge over:
    the repository owner and the signer are always in the record, so a checkout that cannot
    answer leaves one name off rather than publishing nothing.
    """
    from . import ngit as bridge
    from . import ngit_fold

    try:
        data = bridge.run_ngit(repo, ["issue", "view", issue_id])
    except Exception:  # noqa: BLE001 - the `p` tag is enrichment, not the record
        return ""
    if not isinstance(data, dict):
        return ""
    return str(ngit_fold.issue_from_json({**data, "id": data.get("id") or issue_id}).author or "")


def _resolution_note(*, repo: Path, issue_id: str, commit: str, address: str,
                     relays: Sequence[str], secret: str, pr_id: str = "",
                     issue_author: str = "") -> str:
    """The comment on the issue's thread that says how the work landed, published beside the record.

    Returns "" when it published (or the thread already carried it) and the sentence to print
    when it did not. Two artefacts, two jobs: the kind-1631 is the status a client folds and this
    is the sentence a contributor reads. A merge that published the first and not the second is a
    retry for `hng ngit resolved`, not a second merge -- the comment is idempotent on its own
    marker, so the retry publishes the missing half and nothing else.
    """
    from . import ngit as bridge
    from . import ngit_thread

    nevent, subject = ngit_thread.pr_reference(repo, pr_id) if pr_id else ("", "")
    try:
        said = ngit_thread.publish_resolution(
            issue_id=issue_id, commit=commit, address=address, relays=relays, secret=secret,
            pr_id=pr_id, pr_nevent=nevent, pr_subject=subject, issue_author=issue_author)
    except bridge.NgitError as exc:
        return f"the issue's comment did not publish: {exc}"
    return "" if said.ok else f"the issue's comment did not publish: {said.line()}"


def _resolved_publisher(*, repo: Path, address: str, relays: Sequence[str], hint: str,
                        secret: str, maintainers: Sequence[str]) -> Callable[..., Any]:
    """The one writer of an issue's resolved record, shared by the CLI and the bridge pass.

    `scripts/merge_pr.sh` and `hng ngit resolved` write it from the merge side; the pass
    writes it for a merge made off-box, where nothing here published one. Both go through
    `pr_status.publish_resolved`, so the event, the key and the idempotency check cannot
    drift into two records for one issue. The key is the gateway identity -- a maintainer,
    so the bridge reads its own record back -- never the review key, whose word is a
    verdict rather than a merge.

    The comment on the issue's own thread is published here too, through the same one function
    (`_resolution_note`), so both routes converge on one comment the way they converge on one
    status. Its failure is the returned `note`, never the result: the record is the fact the
    board acts on, and losing it because a relay refused a comment would put the issue back to
    open over a sentence.
    """
    from . import pr_status

    def publish(issue_id: str, *, commit: str, pr_id: str = "",
                authors: Sequence[str] = (), issue_author: str = "") -> Any:
        from . import ngit as bridge

        try:
            published = pr_status.publish_resolved(
                issue_id=issue_id, address=address, merge_commit=commit, relays=relays,
                secret=secret, maintainers=maintainers, pr_id=pr_id, authors=authors,
                relay_hint=hint, root=pr_status.root_commit(repo))
        except bridge.NgitError as exc:
            # A refusal here is the pass's error line, never an exception: one issue's record
            # that cannot be built must not cost the pass its other news.
            return bridge.Resolution(error=str(exc))
        note = _resolution_note(repo=repo, issue_id=issue_id, commit=commit, address=address,
                                relays=relays, secret=secret, pr_id=pr_id,
                                issue_author=issue_author)
        return bridge.Resolution(ok=published.ok, event_id=published.event_id,
                                 existing=published.existing,
                                 relays=len(published.delivered), error=published.error,
                                 note=note)

    return publish


def cmd_ngit_resolved(cfg: dict[str, Any], args) -> int:
    """The kind-1631 that resolves the issue a card's work answered.

    The join is the store's, not the card body's: `ngit_links` holds the issue a work card
    came from, while an `Issue:` line in the body is display text a person can edit. With
    `--card` and no issue link this is a quiet no-op (most cards have none), and it reads
    the issue's own status first, so a resolution published once is not published twice.
    """
    from . import ngit as bridge
    from . import ngit_config, ngit_fold, ngit_thread, pr_status

    repo = Path(os.path.expanduser(str(args.repo or os.getcwd())))
    card = str(getattr(args, "card", "") or "").strip()
    issue_ref = str(getattr(args, "issue", "") or "").strip()
    issue_id, issue_author = "", ""
    _crypto, store, _policy, _plane = build(cfg)
    try:
        if card:
            link = store.ngit_link_for_task(card, kind=ngit_fold.KIND_ISSUE)
            if link is None:
                # A card with no issue link: nothing to resolve, and the merge route runs
                # this for every card it finds, so it must not be an error.
                return 0
            issue_id = ngit_fold.event_hex(str(link.get("source_id") or ""))
            issue_author = str(_link_detail(link).get("author") or "")
        else:
            issue_id = ngit_fold.event_hex(issue_ref)
            if not issue_id:
                print(f"ngit resolved: {issue_ref!r} is not an event id or nevent",
                      file=sys.stderr)
                return 1
            link = store.ngit_link_for_source(ngit_fold.KIND_ISSUE, issue_id)
            issue_author = str(_link_detail(link).get("author") or "")
    finally:
        store.close()
    if not issue_id:
        print(f"ngit resolved: {card} has a link with no event id", file=sys.stderr)
        return 1
    if not issue_author:
        issue_author = _issue_author(repo, issue_id)
    try:
        secret, signer, repository, relays, hint = _status_context(cfg, args, repo)
        linked_repo = str((link or {}).get("repo") or "")
        if linked_repo.startswith("30617:") and linked_repo != repository.address:
            raise bridge.NgitError(
                f"issue {issue_id[:8]} is linked in {linked_repo}, but {repo} is"
                f" {repository.address}: resolve it from the checkout it was filed in")
        ngit_cfg = ngit_config.BridgeConfig.from_config(cfg.get("ngit"))
        maintainers = tuple(dict.fromkeys((*ngit_cfg.maintainers, *repository.maintainers)))
        authors = [key for key in (as_hex(issue_author), signer) if key]
        commit = pr_status.full_commit(args.commit)
        proposal = ngit_fold.event_hex(str(getattr(args, "pr", "") or ""))
        if getattr(args, "dry_run", False):
            # A dry run decides the whole thing and prints the events it would publish, having
            # asked the same questions the publish would ask: the status first, then the comment
            # on the issue's own thread that names the proposal and the commit.
            existing = pr_status.resolved_by(relays, repository.address, issue_id, secret,
                                             maintainers)
            if existing:
                print(f"resolved-record {issue_id[:8]}: already resolved by event {existing}")
            else:
                print(json.dumps(pr_status.resolved_event(
                    issue_id=issue_id, address=repository.address, merge_commit=commit,
                    root_commit=pr_status.root_commit(repo), pr_id=proposal, authors=authors,
                    relay_hint=hint), indent=2))
            said = ngit_thread.stated(root_id=issue_id, marker=ngit_thread.MARK_RESOLVED,
                                     value=commit, relays=relays, address=repository.address,
                                     secret=secret)
            nevent, subject = (ngit_thread.pr_reference(repo, proposal) if proposal else ("", ""))
            if said:
                print(f"resolved-comment {issue_id[:8]}: already stated by event {said}")
            else:
                print(json.dumps(ngit_thread.resolution_event(
                    issue_id=issue_id, commit=commit, issue_author=issue_author, pr_id=proposal,
                    pr_nevent=nevent, pr_subject=subject), indent=2))
            return 0
        published = pr_status.publish_resolved(
            issue_id=issue_id, address=repository.address, merge_commit=commit, relays=relays,
            secret=secret, maintainers=maintainers, pr_id=proposal, authors=authors,
            relay_hint=hint, root=pr_status.root_commit(repo))
    except bridge.NgitError as exc:
        print(f"ngit resolved: {exc}", file=sys.stderr)
        return 1
    if not published.ok:
        print(f"resolved-record FAILED {issue_id[:8]}: {published.line()}", file=sys.stderr)
        return 1
    if published.existing:
        # The record is already out. Publishing an identical one would only add a second
        # event saying the same thing to every reader -- whoever wrote it, the issue is
        # resolved, and `scripts/merge_pr.sh` treats this exactly like its own success.
        print(f"resolved-record {issue_id[:8]}: already resolved by event {published.event_id}")
    else:
        print(f"resolved-record {issue_id[:8]} -> {commit} | {published.line()}")
    # The sentence beside the record. Its own idempotency, so a retry after this half failed
    # publishes the comment and nothing else; a failure here is a nonzero exit, because the
    # issue a contributor watches still carries no line saying how it landed.
    note = _resolution_note(repo=repo, issue_id=issue_id, commit=commit,
                            address=repository.address, relays=relays, secret=secret,
                            pr_id=proposal, issue_author=issue_author)
    if note:
        print(f"resolved-comment {issue_id[:8]}: {note}", file=sys.stderr)
        return 1
    return 0


def _plan_link(*, issue_id: str, pr_id: str, relays: Sequence[str], address: str,
               secret: str, issue_author: str = "", issue_nevent: str = "",
               issue_subject: str = "", pr_author: str = "", pr_nevent: str = "",
               pr_subject: str = "") -> int:
    """Print the comments a link would publish, having asked the same questions it would ask.

    One read per thread, exactly as the publish does: a half that is already on the thread is
    named with the event that says it, and a half that is missing is printed as the exact event.
    """
    from . import ngit as bridge
    from . import ngit_thread

    head = f"link-record {pr_id[:8]} <-> {issue_id[:8]}"
    halves = (
        ("issue thread", issue_id, ngit_thread.MARK_PR, pr_id,
         ngit_thread.issue_link_event(issue_id=issue_id, pr_id=pr_id,
                                      issue_author=issue_author, pr_nevent=pr_nevent,
                                      pr_subject=pr_subject)),
        ("PR thread", pr_id, ngit_thread.MARK_ISSUE, issue_id,
         ngit_thread.pr_link_event(pr_id=pr_id, issue_id=issue_id, pr_author=pr_author,
                                   issue_nevent=issue_nevent, issue_subject=issue_subject)),
    )
    try:
        for where, root_id, marker, value, event in halves:
            said = ngit_thread.stated(root_id=root_id, marker=marker, value=value, relays=relays,
                                      address=address, secret=secret)
            if said:
                print(f"{head} | {where}: already stated by event {said}")
                continue
            print(f"{head} | {where}: would publish")
            print(json.dumps(event, indent=2))
    except bridge.NgitError as exc:
        print(f"ngit link: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_ngit_link(cfg: dict[str, Any], args) -> int:
    """The two comments that make an issue and its proposal reference each other.

    The join is the store's, not a body's: `ngit_links` holds the issue a card came from, and
    the cards are the ones the proposal's own commits name (`Card:` trailers) -- an `Issue:`
    line in a body is display text a person may edit, and a comment naming the wrong issue is
    worse than none. A card with no issue link is a quiet no-op, so `scripts/open_pr.sh` can run
    this for every card its commits name without checking the store itself.

    Both threads are read before anything is signed, so a link published once is not published
    twice: a retry -- of the open route, or of a push that landed the proposal and then failed
    here -- costs one read per thread and no event.
    """
    from . import ngit as bridge
    from . import ngit_fold, ngit_thread, pr_status

    repo = Path(os.path.expanduser(str(args.repo or os.getcwd())))
    cards = [str(card).strip() for card in (getattr(args, "card", None) or ())
             if str(card).strip()]
    if not cards:
        print("ngit link: pass --card for each card the proposal's commits name: the issue is"
              " the store's link from that card", file=sys.stderr)
        return 1
    _crypto, store, _policy, _plane = build(cfg)
    links: list[tuple[str, dict[str, Any], str]] = []
    try:
        for card in dict.fromkeys(cards):
            link = store.ngit_link_for_task(card, kind=ngit_fold.KIND_ISSUE)
            if link is None:
                continue        # a card with no issue behind it: most cards, and not an error
            issue_id = ngit_fold.event_hex(str(link.get("source_id") or ""))
            if not issue_id:
                print(f"ngit link: card {card} has a link with no event id", file=sys.stderr)
                return 1
            links.append((issue_id, _link_detail(link), str(link.get("repo") or "")))
    finally:
        store.close()
    if not links:
        return 0
    try:
        secret, _signer, repository, relays, _hint = _status_context(cfg, args, repo)
        detail = pr_status.pr_detail(repo, args.pr)
        pr_id = ngit_fold.event_hex(str(detail.get("id") or ""))
        if not pr_id:
            raise bridge.NgitError(f"ngit pr view {args.pr} named no event id")
        pr_author = str(detail.get("author") or "")
        pr_nevent = ngit_fold.nevent_of({"id": pr_id, "pubkey": as_hex(pr_author),
                                         "kind": ngit_fold.KIND_PR})
        pr_subject = str(detail.get("subject") or "").strip()
    except bridge.NgitError as exc:
        print(f"ngit link: {exc}", file=sys.stderr)
        return 1
    code = 0
    done: set[str] = set()
    for issue_id, note, linked_repo in links:
        if issue_id in done:
            continue
        done.add(issue_id)
        if linked_repo.startswith("30617:") and linked_repo != repository.address:
            print(f"ngit link: issue {issue_id[:8]} is linked in {linked_repo}, but {repo} is"
                  f" {repository.address}: link it from the checkout it was filed in",
                  file=sys.stderr)
            code = 1
            continue
        issue_author = str(note.get("author") or "")
        issue_nevent = str(note.get("nevent") or "")
        issue_subject = str(note.get("subject") or "").strip()
        if getattr(args, "dry_run", False):
            code = max(code, _plan_link(
                issue_id=issue_id, pr_id=pr_id, relays=relays, address=repository.address,
                secret=secret, issue_author=issue_author, issue_nevent=issue_nevent,
                issue_subject=issue_subject, pr_author=pr_author, pr_nevent=pr_nevent,
                pr_subject=pr_subject))
            continue
        try:
            linked = ngit_thread.publish_link(
                pr_id=pr_id, issue_id=issue_id, address=repository.address, relays=relays,
                secret=secret, pr_nevent=pr_nevent, pr_subject=pr_subject,
                issue_nevent=issue_nevent, issue_subject=issue_subject,
                pr_author=pr_author, issue_author=issue_author)
        except bridge.NgitError as exc:
            print(f"ngit link: {exc}", file=sys.stderr)
            code = 1
            continue
        for line in linked.lines():
            print(line)
        if not linked.ok:
            code = 1
    return code


def cmd_preview(args) -> int:
    """The preview CLI: build, inspect, clean, list and serve PR preview environments."""
    cfg = load_config(args.config)
    if args.preview_cmd == "build":
        return _cmd_preview_build(cfg, args)
    if args.preview_cmd == "inspect":
        return _cmd_preview_inspect(cfg, args)
    if args.preview_cmd == "clean":
        return _cmd_preview_clean(cfg, args)
    if args.preview_cmd == "list":
        return _cmd_preview_list(cfg, args)
    return _cmd_preview_serve(cfg, args)


def _preview_store(cfg: dict[str, Any]):
    from .store import Store

    path = Path(os.path.expanduser(str(cfg.get("store") or "gateway.db")))
    path.parent.mkdir(parents=True, exist_ok=True)
    return Store(path)


def _preview_target(cfg: dict[str, Any], args) -> tuple[Any, Any, Any]:
    """Resolve --channel/--repository to the target, its preview config and ngit config."""
    from dataclasses import replace

    from . import ngit as bridge
    from . import ngit_config

    ngit_cfg = ngit_config.BridgeConfig.from_config(cfg.get("ngit"))
    repository_name = str(getattr(args, "repository", "") or "").strip()
    channel = str(getattr(args, "channel", "") or "").strip()
    repo_override = str(getattr(args, "repo", "") or "").strip()
    try:
        if repository_name:
            target = bridge.resolve_repository(cfg, name=repository_name)
            if repo_override:
                path = Path(os.path.expanduser(repo_override))
                if not path.is_dir():
                    raise bridge.NgitError(f"checkout {path} does not exist")
                target = replace(target, repo=path)
        elif channel:
            target = bridge.resolve_target(cfg, channel=channel,
                                           repo=repo_override or None)
        else:
            raise bridge.NgitError("--channel <conversation> or --repository <name> is"
                                   " required")
    except bridge.NgitError as exc:
        raise _PassRefused(str(exc)) from exc
    try:
        repository = bridge.Ngit(target.repo).repository()
        target = replace(target, address=repository.address,
                         default_branch=bridge.default_branch(target.repo))
    except Exception:  # noqa: BLE001 - a plain checkout keys on its path, as the pass does
        pass
    preview_cfg = ngit_config.preview_for(ngit_cfg, target)
    if preview_cfg is None:
        known = ", ".join(preview.name for preview in ngit_cfg.previews) or "none"
        label = target.name or target.project or target.repo.name
        raise _PassRefused(
            f"no enabled ngit.previews entry for {label} (configured: {known})")
    return target, preview_cfg, ngit_cfg


def _preview_link(store, repo_key: str, ref: str) -> dict[str, Any]:
    """Resolve a PR id, nevent or short hex id to the repository's link row."""
    from . import ngit_fold
    from .ngit import KIND_PR, NgitError

    text = str(ref or "").strip()
    if not text:
        raise NgitError("a PR id, nevent or short id is required")
    identifier = ngit_fold.event_hex(text)
    link = store.ngit_link(repo_key, KIND_PR, identifier) if identifier else None
    if link is None and re.fullmatch(r"[0-9a-fA-F]{8,64}", text):
        prefix = text.lower()
        matches = [row for row in store.ngit_links(repo_key, KIND_PR)
                   if str(row.get("source_id") or "").startswith(prefix)]
        if len(matches) == 1:
            link = matches[0]
        elif len(matches) > 1:
            raise NgitError(f"{text} matches {len(matches)} PRs; use a longer prefix or"
                            " the nevent")
    if link is None:
        raise NgitError(f"no PR {text!r} is linked for this repository")
    return link


def _preview_commenter(cfg: dict[str, Any], target, ngit_cfg, *, relays=()):
    """The PR-comment publisher for preview announcements, or None when there is no way to send.

    Signed by the gateway's own identity: a preview link is an output, not a permission
    decision, so there is no separate Preview Bot key and no allowlist entry for it. A
    deployment with no identity or no relays posts nothing on the PR and the preview still
    lands on the card.
    """
    from . import ngit as bridge
    from . import previews

    if not target.address:
        return None
    identity = cfg.get("identity") if isinstance(cfg.get("identity"), dict) else {}
    if not any(identity.get(key) for key in ("secret_credential", "secret_env", "secret_file")):
        return None
    urls = tuple(relays or ())
    if not urls:
        try:
            hints = tuple(bridge.Ngit(target.repo).repository().relays or ())
        except Exception:  # noqa: BLE001 - no announcement hints is not a failure
            hints = ()
        urls = tuple(dict.fromkeys((*hints, *read_relays(cfg))))[:8]
    if not urls:
        return None
    try:
        secret = secret_from(cfg)
    except SystemExit:
        return None
    return previews.PrCommentPublisher(urls, secret=secret)


def _preview_manager(cfg: dict[str, Any], store, target, preview_cfg, ngit_cfg):
    from . import ngit as bridge
    from . import previews
    from .kanban import Board, BoardError
    from .projects import hermes_home

    def board_factory(slug: str):
        try:
            return Board(bridge.board_path(slug, home=hermes_home()))
        except BoardError:
            return None

    return previews.PreviewManager(
        store=store, repo_key=target.key, repo_path=target.repo, config=preview_cfg,
        root=previews.previews_root(ngit_cfg.previews_root), board_factory=board_factory)


def _cmd_preview_build(cfg: dict[str, Any], args) -> int:
    from .ngit import NgitError

    try:
        target, preview_cfg, ngit_cfg = _preview_target(cfg, args)
    except _PassRefused as exc:
        print(f"preview: {exc}", file=sys.stderr)
        return 2
    store = _preview_store(cfg)
    try:
        try:
            link = _preview_link(store, target.key, args.pr)
        except NgitError as exc:
            print(f"preview: {exc}", file=sys.stderr)
            return 1
        state = str(link.get("state") or "")
        if state in ("merged", "closed", "declined") and not args.force:
            print(f"preview: PR {str(link.get('source_id'))[:8]} is {state}; pass --force to"
                  " build a preview anyway", file=sys.stderr)
            return 1
        detail = _link_detail(link)
        pr_id = str(link.get("source_id") or "")
        tip = str(detail.get("tip") or detail.get("commit") or "")
        manager = _preview_manager(cfg, store, target, preview_cfg, ngit_cfg)
        if not args.no_announce:
            manager.pr_comment = _preview_commenter(cfg, target, ngit_cfg)
        result = manager.build(
            pr_id, tip=tip, branch=str(detail.get("branch") or ""),
            nevent=str(detail.get("nevent") or ""), subject=str(detail.get("subject") or ""),
            task_id=str(link.get("task_id") or ""), board=str(link.get("board") or ""),
            author=as_hex(str(detail.get("author") or "")),
            announce=not args.no_announce, force=True)
        record = store.preview_get(target.key, pr_id)
    finally:
        store.close()
    if args.json:
        print(json.dumps({
            **{key: getattr(result, key) for key in (
                "ok", "status", "pr_id", "tip", "url", "error", "log_tail", "size_bytes",
                "duration_s", "deferred")},
            "record": record,
        }, indent=2))
        return 0 if result.ok else 1
    if result.ok:
        print(f"preview ready: {result.url} (tip {result.tip[:12]},"
              f" {result.size_bytes / (1024 * 1024):.1f} MB, {result.duration_s:.1f}s)")
        return 0
    if result.deferred:
        print(f"preview deferred: {result.error}", file=sys.stderr)
        return 1
    print(f"preview build failed: {result.error}", file=sys.stderr)
    if result.log_tail:
        print(result.log_tail, file=sys.stderr)
    return 1


def _cmd_preview_inspect(cfg: dict[str, Any], args) -> int:
    from . import previews
    from .ngit import NgitError

    try:
        target, preview_cfg, ngit_cfg = _preview_target(cfg, args)
    except _PassRefused as exc:
        print(f"preview: {exc}", file=sys.stderr)
        return 2
    store = _preview_store(cfg)
    try:
        try:
            link = _preview_link(store, target.key, args.pr)
        except NgitError as exc:
            print(f"preview: {exc}", file=sys.stderr)
            return 1
        pr_id = str(link.get("source_id") or "")
        manager = _preview_manager(cfg, store, target, preview_cfg, ngit_cfg)
        row = manager.inspect(pr_id)
    finally:
        store.close()
    if row is None:
        print(f"preview: no preview for PR {pr_id[:8]}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(row, indent=2))
        return 0
    status = str(row.get("status") or "")
    print(f"PR {pr_id[:8]}: {status}" + (f" ({row.get('reason')})"
                                         if row.get("reason") else ""))
    print(f"repo:   {row.get('repo_name')}")
    print(f"tip:    {str(row.get('tip') or '')[:12] or '-'}")
    if status == previews.READY and row.get("url"):
        print(f"url:    {row.get('url')}")
    else:
        print(f"url:    (not served while {status})")
    if row.get("size_bytes"):
        print(f"size:   {int(row['size_bytes']) / (1024 * 1024):.1f} MB")
    if row.get("built_at"):
        print(f"built:  {time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(int(row['built_at'])))}")
    if row.get("error"):
        print(f"error:  {row.get('error')}")
    if row.get("log_tail"):
        print("log tail:")
        for line in str(row["log_tail"]).splitlines()[-20:]:
            print(f"  {line}")
    return 0


def _cmd_preview_clean(cfg: dict[str, Any], args) -> int:
    from .ngit import NgitError

    try:
        target, preview_cfg, ngit_cfg = _preview_target(cfg, args)
    except _PassRefused as exc:
        print(f"preview: {exc}", file=sys.stderr)
        return 2
    store = _preview_store(cfg)
    try:
        try:
            link = _preview_link(store, target.key, args.pr)
        except NgitError as exc:
            print(f"preview: {exc}", file=sys.stderr)
            return 1
        pr_id = str(link.get("source_id") or "")
        manager = _preview_manager(cfg, store, target, preview_cfg, ngit_cfg)
        row = manager.clean(pr_id)
        busy = row is None and store.preview_get(target.key, pr_id) is not None
    finally:
        store.close()
    if row is None:
        if busy:
            if args.json:
                print(json.dumps({"removed": None, "busy": True}))
            else:
                print(f"preview: PR {pr_id[:8]} has a build in progress; clean it when the"
                      " build finishes", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"removed": None}))
        else:
            print(f"preview: no preview for PR {pr_id[:8]}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"removed": row}, indent=2))
    else:
        print(f"preview cleaned: PR {pr_id[:8]} (was {row.get('reason') or 'removed'})")
    return 0


def _cmd_preview_list(cfg: dict[str, Any], args) -> int:
    store = _preview_store(cfg)
    try:
        rows = store.previews_list(status=args.status or None)
    finally:
        store.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no previews")
        return 0
    for row in rows:
        status = str(row.get("status") or "")
        url = row.get("url") if status == "ready" else "-"
        print(f"{str(row.get('repo_name') or '-'):<16} {str(row.get('pr_id') or '')[:8]}"
              f"  {status:<8} tip {str(row.get('tip') or '')[:8] or '-':<8}  {url or '-'}")
    return 0


def _cmd_preview_serve(cfg: dict[str, Any], args) -> int:
    import signal

    from . import ngit_config, previews
    from .preview_server import PreviewServer

    configure_logging(verbose=getattr(args, "verbose", False))
    ngit_cfg = ngit_config.BridgeConfig.from_config(cfg.get("ngit"))
    listen = str(getattr(args, "listen", None) or ngit_cfg.previews_listen or
                 previews.DEFAULT_PREVIEWS_LISTEN)
    try:
        host, port = previews.parse_listen(listen)
    except previews.PreviewError as exc:
        print(f"preview: {exc}", file=sys.stderr)
        return 2
    store = _preview_store(cfg)
    server = PreviewServer(store, host=host, port=port)

    async def run() -> None:
        await server.start()
        print(f"preview server listening on {server.address[0]}:{server.address[1]}",
              flush=True)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:  # pragma: no cover
                pass
        await stop.wait()
        await server.stop()
        store.close()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    return 0


def cmd_deps(args) -> int:
    """The weekly dependency pipeline: a separate oneshot, never the daemon's poll loop."""
    from .deps import DepsConfigError, load_deps_config, run_deps

    cfg = load_config(args.config)
    try:
        deps = load_deps_config(cfg)
    except DepsConfigError as exc:
        print(f"deps: {exc}", file=sys.stderr)
        return 2
    dry_run = bool(getattr(args, "dry_run", False) or getattr(args, "deps_cmd", "") == "dry-run")
    return run_deps(deps, dry_run=dry_run, only_repo=getattr(args, "repo", None))


def cmd_control(args) -> int:
    """Where a confirmation goes per plane, and who is trusted enough not to need one."""
    cfg = load_config(args.config)
    control = ControlConfig.from_config(cfg.get("control"))
    if args.json:
        print(json.dumps({
            "targets": control.targets,
            "trusted_npubs": sorted(control.trusted),
            "planes": {plane: sorted(keys) for plane, keys in control.per_plane.items()},
            "problems": list(control.problems),
        }, indent=2))
        return 0
    for problem in control.problems:
        print(f"config: {problem}", file=sys.stderr)
    print("control pane")
    for line in control.describe():
        print(f"  {line}")
    return 0


def cmd_concord(args) -> int:
    """Concord invites and channels: what is held, and accepting an invite (the human's yes).

    `hng concord` lists what this gateway recorded, with the state each invite is in.
    `hng concord <id>` publishes the Guestbook join the daemon would have published for a
    trusted inviter, so an invite held for a human can be released without editing config
    or waiting for the daemon to restart. Both read and write the same row, so the daemon's
    next refresh sees the community as joined.

    `hng concord channels` is the other half of that: the channel ids every joined
    community has, which are what `concord.projects` entries must be keyed by. It performs
    the same Control-plane read the daemon's refresh does, so it sees the same channel list
    (see `list_concord_channels`).
    """
    from .planes.concord import read as concord_read
    from .planes.concord import write as concord_write

    cfg = load_config(args.config)
    if args.invite == "channels":
        return list_concord_channels(cfg, args)
    crypto, store, _policy, _plane = build(cfg)
    if not args.invite:
        return list_invites(store, args)

    row = store.concord_invite(args.invite)
    if row is None:
        print(f"no invite {args.invite!r}: `hng concord` lists what this gateway holds",
              file=sys.stderr)
        return 1
    label = row["name"] or row["community_id"][:12] + "..."
    if row["status"] == "joined" or store.concord_joined(row["community_id"]):
        print(f"{label}: already joined (invite {row['id']})")
        return 0
    invite = concord_read.Invite(bundle=row["bundle"], inviter=row["inviter"],
                                 relay="", wrap_id=row["id"])
    try:
        results = asyncio.run(concord_write.join_guestbook(crypto.keys, invite))
    except Exception as exc:  # noqa: BLE001 - report, do not traceback at an operator
        store.decide_invite(row["id"], status="failed",
                            why=f"join raised {type(exc).__name__}: {exc}"[:300],
                            decided_by="cli")
        print(f"{label}: join FAILED ({type(exc).__name__}: {exc})"[:300], file=sys.stderr)
        return 1
    ok = any(outcome == "ok" for outcome in results.values())
    store.decide_invite(row["id"], status="joined" if ok else "failed",
                        why="accepted by hand" if ok else "no relay accepted the join",
                        decided_by="cli")
    if args.json:
        print(json.dumps({"id": row["id"], "community": row["community_id"],
                          "name": row["name"], "status": "joined" if ok else "failed",
                          "relays": results}, indent=2))
        return 0 if ok else 1
    for relay, outcome in results.items():
        print(f"    {relay}: {outcome}")
    print(f"{label}: {'joined' if ok else 'FAILED'}")
    return 0 if ok else 1


def list_invites(store: Store, args) -> int:
    rows = store.concord_invites(args.limit, status="held" if args.held else None)
    if args.json:
        # The bundle is key material, not a listing's business: every other field is.
        print(json.dumps({"invites": [
            {key: value for key, value in row.items() if key != "bundle"} for row in rows
        ]}, indent=2))
        return 0
    if not rows:
        print("no concord invites recorded")
        return 0
    held = sum(1 for row in rows if row["status"] == "held")
    print(f"{len(rows)} concord invite(s), {held} held")
    for row in rows:
        print(f"  {row['status']:<8} {row['name'] or '(unnamed)'}  {row['id']}")
        print(f"           community {row['community_id']}  from {row['inviter']}")
        if row.get("why"):
            print(f"           {row['why']}")
        if row["status"] == "held":
            print(f"           accept: hng concord {row['id']}")
    return 0


def list_concord_channels(cfg: dict[str, Any], args) -> int:
    """The channel ids every joined community grants, as the keys `concord.projects` needs.

    A channel's id and name live on the Control plane, not in any one invite: an owner mints
    one invite per room, so the live store's joined rows can name only a fraction of the
    community's channels. This therefore performs the same Control-plane read a refresh
    does — no new kind of round trip — and falls back to the stored grants, with a note on
    stderr, when a relay does not answer: a listing that cannot see the Control plane is
    still better than no listing, as long as it says which it is.

    A held invite contributes nothing: nothing joined it, so its channels are not live.

    `--json` is `[{"id", "name", "community"}]` with a stable key order — ids first because
    they are the value being copied into config, names as the human's check, and the
    community because an entry may need `community:` to address a pass named by id alone.
    """
    from .planes.concord.plane import joined_communities

    path = Path(os.path.expanduser(str(cfg.get("store") or "gateway.db")))
    if not path.exists():
        print(f"no store at {path}: nothing has been joined yet", file=sys.stderr)
        return 1
    store = Store(path)
    try:
        communities = joined_communities(store.concord_invites(limit=50))
    finally:
        store.close()
    wanted = str(getattr(args, "community", "") or "").strip().lower()
    if wanted:
        communities = [community for community in communities
                       if community.community_id.lower() == wanted]
        if not communities:
            print(f"no joined community {args.community!r}: `hng concord` lists what this "
                  "gateway holds", file=sys.stderr)
            return 1

    rows, notes = asyncio.run(_concord_channels(communities))
    for note in notes:
        print(f"concord channels: {note}", file=sys.stderr)
    rows.sort(key=lambda row: (row["community"], row["name"].lower(), row["id"]))
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no concord channels recorded")
        return 0
    names = {community.community_id: community.name for community in communities}
    print(f"{len(rows)} channel(s) in {len(names)} community(ies)")
    for community_id in sorted(names, key=lambda cid: (names[cid].lower(), cid)):
        print(f"{names[community_id] or '(unnamed)'}  {community_id}")
        for row in rows:
            if row["community"] == community_id:
                print(f"  {row['id']}  {row['name'] or '(unnamed)'}")
    return 0


async def _concord_channels(communities: list[Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Rows from the Control plane, or the stored grants when a relay does not answer."""
    from .planes.concord import read as concord_read
    from .planes.concord.channels import streams as channel_streams

    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    for community in communities:
        label = community.name or community.community_id[:12]
        try:
            loaded = await concord_read.load_community(community.invite)
        except Exception as exc:  # noqa: BLE001 - a listing reports what it could not read
            notes.append(f"{label}: cannot read the Control plane ({exc}); "
                         f"listing the stored grants")
            loaded = None
        readable = channel_streams(community.invite, loaded.channels) if loaded else []
        if readable:
            rows.extend({"id": stream.channel_id, "name": stream.name,
                         "community": community.community_id} for stream in readable)
            continue
        if loaded is not None:
            notes.append(f"{label}: the Control plane names no readable channel; "
                         f"listing the stored grants")
        for grant in community.invite.bundle.get("channels") or []:
            ident = str(grant.get("id") or "").strip()
            if not ident:
                continue
            rows.append({"id": ident, "name": str(grant.get("name") or ""),
                         "community": community.community_id})
    return rows, notes


def cmd_drops(args) -> int:
    """Refused messages: what policy dropped, why, and when — the `drops` op's client.

    A refusal is final for its frame, so the row is evidence rather than work; `--json` carries
    a `fix` on every row and one `next` line for the live ones, because the reason decides
    whether the remedy is configuration (the `route_*` class, which is re-offered), a bound
    that resets (a rate limit, a bot cap), or nothing at all (an echo).
    """
    import datetime

    from . import advice

    cfg = load_config(args.config)
    _crypto, store, _policy, _plane = build(cfg)
    ttl_s = drops_ttl_seconds(cfg.get("drops"))
    since = args.since
    if args.since_hours:
        since = int(time.time()) - args.since_hours * 3600
    result = store.drops(plane=args.plane, reason=args.reason, since=since,
                         limit=args.limit, ttl_s=ttl_s)
    if args.json:
        payload = dict(result)
        payload["drops"] = [dict(row, fix=advice.drop_fix(str(row.get("reason") or "")))
                            for row in result["drops"]]
        payload["next"] = advice.drops_next(result)
        print(json.dumps(payload, indent=2))
        return 0
    print(f"{result['total']} drop(s): {result['live']} live, {result['expired']} expired"
          f" (ttl {ttl_s // 3600}h)")
    for row in result["drops"]:
        when = datetime.datetime.fromtimestamp(
            row["received_at"], datetime.UTC).strftime("%d %b %H:%M")
        mark = "  [expired]" if row["expired"] else ""
        print(f"[{when}] {row['plane']:<7} {row['sender'][:12]}… {row['reason']}"
              f"  {row['why']}{mark}")
    return 0


def cmd_media(args) -> int:
    """Fetch one blob an inbound message references — the same path `media.get` takes."""
    cfg = load_config(args.config)
    _crypto, store, _policy, _plane = build(cfg)
    media_cfg = media_config(cfg.get("media"))
    if not media_cfg.enabled:
        print("media is disabled: set media.enabled: true", file=sys.stderr)
        return 1
    ref = args.ref.strip()
    try:
        entry = (resolve_attachment(store, url=ref)
                 if ref.startswith(("http://", "https://"))
                 else resolve_attachment(store, sha256=ref.lower()))
        result = media_cfg.fetcher().fetch(entry)
    except MediaError as exc:
        print(f"{exc.code}: {exc}", file=sys.stderr)
        return 1
    store.mark_media_fetched(result["sha256"], result["path"])
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        cached = " (cached)" if result["cached"] else ""
        print(f"{result['path']}  {result['mime']}  {result['size']} bytes{cached}")
    return 0


def cmd_policy_test(args) -> int:
    cfg = load_config(args.config)
    store = Store(Path(os.path.expanduser(cfg.get("store", "gateway.db"))),
                  identity="policy-test")
    try:
        policy = Policy(
            {"groups": normalise_groups(cfg), "deny": normalise_deny(cfg),
             "policies": cfg.get("policies"), "defaults": cfg.get("defaults"),
             "rate_limit": cfg.get("rate_limit"), "bots": cfg.get("bots")},
            bot_lookup=(lambda _sender: True) if args.bot else None,
            echo_lookup=lambda peer, since: [row["content"] or ""
                                             for row in store.recent_outbound(peer, since)],
        )
        d = policy.decide(sender=to_hex(args.sender), kind=args.kind,
                          mention=args.mention, dm=args.dm, event_id=args.event_id,
                          text=args.text, plane=args.plane)
    finally:
        store.close()
    print(json.dumps(d.to_frame(), indent=2))
    return 0



def cmd_skill(args) -> int:
    """The repository's own skill: print it, install it, or prove the install is this build's.

    `--print` is the acceptance path for a clean checkout: the file's text and nothing else,
    so a reader can pipe it. An install is idempotent (a matching file is left alone) and
    refuses to replace an edited copy without `--force`. `status` exits 1 when the installed
    copy differs from, or is missing files of, this build -- the same question, and the same
    exit code, as `hng adapter status` for the plugin copy.
    """
    from . import skill

    if getattr(args, "skill_cmd", "install") == "status":
        state = skill.status(args.profile, installed=getattr(args, "installed", None))
        if getattr(args, "json", False):
            print(json.dumps(state.as_dict(), indent=2))
        else:
            print("\n".join(state.lines()))
        return 0 if state.ok else 1
    if getattr(args, "print_", False):
        try:
            sys.stdout.write(skill.content())
        except skill.SkillError as exc:
            print(f"skill: {exc}", file=sys.stderr)
            return 1
        return 0
    try:
        result = skill.install(args.profile, force=bool(args.force))
    except skill.SkillError as exc:
        print(f"skill: {exc}", file=sys.stderr)
        return 1
    where = f"profile {args.profile!r}" if args.profile else "the shared skills tree"
    if result.action == "current":
        print(f"{skill.NAME}: already current at {result.path} ({where})")
    else:
        print(f"{skill.NAME}: installed at {result.path} ({where}; "
              f"{len(result.written)} file(s) written)")
    return 0


def cmd_adapter(args) -> int:
    """The live Hermes plugin copy: compare it with this build's adapter, or write it.

    `status` exits 1 when the copies differ or one cannot be read -- an unproven copy is the
    fact the operator asked about -- and 2 when the config it was pointed at will not parse,
    like every other verb that refuses before touching anything. `install` backs the live copy
    up, writes this build's file and verifies it, and leaves the restart to the operator: it
    never restarts a unit, because a deployment is a decision and a copy is not one.
    """
    from . import adapter_copy

    cfg: dict[str, Any] = {}
    found = resolve_config_path(args.config)
    if found is None:
        if args.config:
            print(f"adapter: no config at {args.config}", file=sys.stderr)
            return 2
    else:
        try:
            loaded = load_config(str(found))
        except (SystemExit, yaml.YAMLError, OSError) as exc:
            print(f"adapter: {exc}", file=sys.stderr)
            return 2
        if isinstance(loaded, dict):
            cfg = loaded
    live = getattr(args, "live", None)
    if args.adapter_cmd == "status":
        state = adapter_copy.status(cfg, live=live)
        if getattr(args, "json", False):
            print(json.dumps(state.as_dict(), indent=2))
        else:
            print("\n".join(state.lines()))
        return 0 if state.ok else 1
    try:
        result = adapter_copy.install(cfg, live=live)
    except adapter_copy.AdapterError as exc:
        print(f"adapter: {exc}", file=sys.stderr)
        return 2
    if result.action == "current":
        print(f"adapter: {result.target} is already this build's adapter "
              f"(sha256 {result.after}); nothing written")
    else:
        print(f"adapter: wrote {result.source} to {result.target} (sha256 {result.after})")
        if result.backup is not None:
            print(f"adapter: the copy it replaced is {result.backup}")
    print(f"adapter: Hermes imports the plugin at start, so restart it yourself: "
          f"sudo systemctl restart {adapter_copy.UNIT} (this command never restarts a unit)")
    return 0


def cmd_doctor(args) -> int:
    """One preflight over the config, identity, store, socket, ngit, adapter, mappings, schedules.

    Every failing check names its fix, `--json` carries the same shape, and the exit code is
    1 when anything failed — so a fresh host can be driven to green by the output alone.
    """
    from . import doctor

    found = resolve_config_path(args.config)
    if found is None:
        path = str(args.config or DEFAULT_CONFIG)
        report = doctor.Report(config=path, checks=(doctor.Check(
            "config", False, f"no config found at {path}",
            "write config.yaml beside the checkout (start from config.example.yaml) or pass "
            "`hng --config <path> doctor`"),))
    else:
        try:
            cfg = load_config(str(found))
        except (SystemExit, yaml.YAMLError, OSError) as exc:
            message = str(exc) or exc.__class__.__name__
            report = doctor.Report(config=str(found), checks=(doctor.Check(
                "config", False, message,
                f"fix the YAML in {found} (compare with config.example.yaml)"),))
        else:
            if not isinstance(cfg, dict):
                report = doctor.Report(config=str(found), checks=(doctor.Check(
                    "config", False,
                    f"{found} parses to a {type(cfg).__name__}, not a mapping of settings",
                    "a config is a YAML mapping: start from config.example.yaml"),))
            else:
                report = doctor.run(cfg, config_path=found, socket=args.socket)
    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
    else:
        print(f"config: {report.config}")
        for line in report.lines():
            print(line)
    return 0 if report.ok else 1


STOP_BUDGET_S = 8.0


def cmd_serve(args) -> int:
    import logging
    import os
    import signal

    from .advertise import AdvertiseError
    from .gateway import Gateway, MarmotOwnershipError
    from .routing import RoutingConfigError
    from .server import SocketPathError

    # DEBUG is the documented way to read a full key from the journal: at INFO the
    # filter keeps eight characters of an npub and redacts an nsec entirely.
    configure_logging(verbose=args.verbose)
    cfg = load_config(args.config)
    try:
        gw = Gateway(cfg, socket_path=args.socket,
                     config_path=resolve_config_path(args.config))
    except MarmotOwnershipError as exc:
        # The guard working, not a crash: one line with both ways out, and a non-zero
        # exit so systemd records a failed start instead of a daemon that runs wrong.
        print(f"refusing to start: {exc}", file=sys.stderr)
        return 2
    except RoutingConfigError as exc:
        # A turn routed by a rule that cannot be honoured is a run on the wrong model or
        # the wrong account, so this is also a start that must not happen. `hng route
        # --check` reports the same problems without starting anything.
        print(f"refusing to start: routing: {exc}", file=sys.stderr)
        return 2
    except ProfilesConfigError as exc:
        # A route that names a profile Hermes cannot run a turn as is a turn under the wrong
        # identity, so this is also a start that must not happen. `hng profiles --check`
        # reports the same problems without starting anything.
        print(f"refusing to start: profiles: {exc}", file=sys.stderr)
        return 2
    except AdvertiseError as exc:
        # `advertise.publish` names something this daemon cannot advertise. Publishing
        # nothing while the config says otherwise is the one outcome a menu must not have.
        print(f"refusing to start: profile: {exc}", file=sys.stderr)
        return 2
    except SocketPathError as exc:
        # Too long for the kernel's AF_UNIX field: the fix is a config edit, so say that
        # instead of letting asyncio turn it into `OSError: AF_UNIX path too long`.
        print(f"refusing to start: socket: {exc}", file=sys.stderr)
        return 2

    async def run() -> None:
        await gw.start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:  # pragma: no cover
                pass
        await stop.wait()
        log = logging.getLogger("hng")
        log.info("stop requested; shutting down")
        # A clean stop, but never an unbounded one: something in the worker/executor
        # teardown can hold the loop past systemd's TimeoutStopSec, and the resulting
        # SIGKILL loses in-flight publishes. Give it a budget, then exit on our terms.
        try:
            await asyncio.wait_for(gw.stop(), STOP_BUDGET_S)
            log.info("shutdown complete")
        except (asyncio.TimeoutError, TimeoutError):
            log.warning("shutdown exceeded %ss; exiting anyway", STOP_BUDGET_S)
        logging.shutdown()
        os._exit(0)

    asyncio.run(run())
    return 0

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hng", description="Hermes Nostr Gateway")
    parser.add_argument("--config", help="path to config.yaml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_listen = sub.add_parser("listen", help="stream inbound DMs")
    p_listen.add_argument("--once", action="store_true", help="one-shot fetch, then exit")
    p_listen.add_argument("--limit", type=int, default=50)
    p_listen.add_argument("--since-hours", type=int, default=None)
    p_listen.add_argument("--json", action="store_true")
    p_listen.add_argument("--mark-read", action="store_true")
    p_listen.set_defaults(func=cmd_listen)

    p_send = sub.add_parser("send", help="send a NIP-17 DM, or a Concord channel message")
    p_send.add_argument("--to", required=True)
    p_send.add_argument("--text", required=True)
    p_send.add_argument("--reply-to", default=None)
    p_send.set_defaults(func=cmd_send)

    p_status = sub.add_parser("status", help="identity, store and live relay health")
    p_status.add_argument("--socket", default=None, help="daemon socket override")
    p_status.add_argument("--quiet-minutes", type=int, default=30,
                          help="report a connected relay with no events for this long "
                               "(0 disables; default 30)")
    p_status.add_argument("--json", action="store_true", help="machine-readable verdicts")
    p_status.add_argument("--check", action="store_true",
                          help="exit 1 when the daemon is unreachable or a relay is unhealthy")
    p_status.add_argument("-v", "--verbose", action="store_true",
                          help="also show each worker's last stderr line (diagnostics)")
    p_status.set_defaults(func=cmd_status)

    p_health = sub.add_parser("health", help="one call: per-plane health for a cron to read")
    p_health.add_argument("--socket", default=None, help="daemon socket override")
    p_health.add_argument("--quiet-minutes", type=int, default=30,
                          help="silence window before a relay reads quiet (default 30)")
    p_health.add_argument("--pending-stale-minutes", type=int, default=10,
                          help="undelivered backlog older than this is degraded (default 10)")
    p_health.add_argument("--json", action="store_true", help="the whole frame, for a cron")
    p_health.add_argument("--check", action="store_true",
                          help="exit 1 when degraded or when the daemon is not running")
    p_health.set_defaults(func=cmd_health)

    p_web = sub.add_parser(
        "web", help="status and setup page (HTTP) for the packaged app; Basic auth when "
                    "HNG_WEB_PASSWORD is set")
    p_web.add_argument("--listen", default="127.0.0.1:8099",
                       help="host:port to bind (default 127.0.0.1:8099)")
    p_web.add_argument("--socket", default=None, help="daemon socket override")
    p_web.add_argument("--quiet-minutes", type=int, default=30,
                       help="silence window before a relay reads quiet (default 30)")
    p_web.add_argument("--hermes-home", default=None,
                       help="Hermes home to look for the Nostr plugin in "
                            "(default: $HNG_HERMES_HOME; unset = do not check)")
    p_web.add_argument("-v", "--verbose", action="store_true", help="DEBUG logging")
    p_web.set_defaults(func=cmd_web)

    p_serve = sub.add_parser("serve", help="run the gateway daemon (socket + relays)")
    p_serve.add_argument("--socket", default=None, help="socket path override")
    p_serve.add_argument("-v", "--verbose", action="store_true",
                         help="DEBUG logging: full npubs in log lines (INFO keeps 8 characters)")
    p_serve.set_defaults(func=cmd_serve)

    p_recent = sub.add_parser("recent", help="recent messages")
    p_recent.add_argument("-n", "--number", type=int, default=20)
    p_recent.set_defaults(func=cmd_recent)

    p_drops = sub.add_parser("drops", help="messages policy refused, with reason and time")
    p_drops.add_argument("--plane", default=None,
                         help="nip17, nip01, nip04, iris, marmot or concord")
    p_drops.add_argument("--reason", default=None,
                         help="not_allowlisted, rate_limited or digest_quota")
    p_drops.add_argument("--since", type=int, default=None, help="epoch seconds")
    p_drops.add_argument("--since-hours", type=int, default=None,
                         help="only drops received in the last N hours")
    p_drops.add_argument("-n", "--limit", type=int, default=50)
    p_drops.add_argument("--json", action="store_true")
    p_drops.set_defaults(func=cmd_drops)

    p_media = sub.add_parser("media", help="fetch a Blossom blob an inbound message references")
    p_media.add_argument("ref", help="the blob's sha256, or the imeta url")
    p_media.add_argument("--json", action="store_true")
    p_media.set_defaults(func=cmd_media)

    p_projects = sub.add_parser("projects", help="channel -> checkout mapping (concord.projects)")
    p_projects.add_argument("--json", action="store_true")
    p_projects.add_argument("--check", action="store_true",
                            help="exit 1 unless every declared checkout, project and board "
                                 "is there")
    p_projects.set_defaults(func=cmd_projects)

    p_doctor = sub.add_parser(
        "doctor", help="one preflight: config, identity, store, socket, ngit, checkout, "
                       "adapter, mappings, schedules")
    p_doctor.add_argument("--socket", default=None, help="daemon socket override")
    p_doctor.add_argument("--json", action="store_true",
                          help="machine-readable checks; exit 1 when any fails")
    p_doctor.set_defaults(func=cmd_doctor)

    p_skill = sub.add_parser("skill", help="the repository's own agent skill")
    skill_sub = p_skill.add_subparsers(dest="skill_cmd", required=True)
    p_skill_install = skill_sub.add_parser(
        "install", help="install the bundled skill into Hermes' skills tree")
    p_skill_install.add_argument("--profile", default=None,
                                 help="install into this Hermes profile instead of the shared "
                                      "skills tree")
    p_skill_install.add_argument("--print", dest="print_", action="store_true",
                                 help="print the skill to stdout instead of installing it")
    p_skill_install.add_argument("--force", action="store_true",
                                 help="replace an existing, different copy")
    p_skill_install.set_defaults(func=cmd_skill)
    p_skill_status = skill_sub.add_parser(
        "status", help="is the installed skill this build's? (exit 1 when it is not)")
    p_skill_status.add_argument("--profile", default=None,
                                help="compare this Hermes profile's copy instead of the "
                                     "shared skills tree")
    p_skill_status.add_argument("--installed", default=None,
                                help="compare this copy instead of the default location")
    p_skill_status.add_argument("--json", action="store_true",
                                help="both trees and every file's hashes, machine-readable")
    p_skill_status.set_defaults(func=cmd_skill)

    p_adapter = sub.add_parser(
        "adapter", help="the live Hermes plugin copy: does it match this build's adapter?")
    adapter_sub = p_adapter.add_subparsers(dest="adapter_cmd", required=True)
    p_adapter_status = adapter_sub.add_parser(
        "status", help="compare the live copy with this build's adapter (exit 1 when they differ)")
    p_adapter_status.add_argument("--live", default=None,
                                  help="the live copy (default: $NOSTR_PLUGIN_PATH, then the "
                                       "config's adapter.path, then "
                                       "$HERMES_HOME/plugins/nostr/adapter.py)")
    p_adapter_status.add_argument("--json", action="store_true",
                                  help="both hashes and mtimes, machine-readable")
    p_adapter_status.set_defaults(func=cmd_adapter)
    p_adapter_install = adapter_sub.add_parser(
        "install", help="back the live copy up and write this build's adapter (never restarts)")
    p_adapter_install.add_argument("--live", default=None,
                                   help="the live copy (same default as `adapter status`)")
    p_adapter_install.set_defaults(func=cmd_adapter)

    p_profiles = sub.add_parser(
        "profiles", help="which Hermes profile each plane and channel runs as")
    p_profiles.add_argument("--check", action="store_true",
                            help="exit 1 unless every route names a profile Hermes can run a "
                                 "turn as")
    p_profiles.add_argument("--json", action="store_true")
    p_profiles.set_defaults(func=cmd_profiles)

    p_profile = sub.add_parser(
        "profile", help="what this identity advertises: kind-0 profile + kind-10304 menu")
    p_profile.add_argument("--socket", help="gateway socket (default: the configured one)")
    p_profile.add_argument("--json", action="store_true", default=False)
    profile_sub = p_profile.add_subparsers(dest="profile_cmd")
    p_profile_show = profile_sub.add_parser(
        "show", help="what is configured, and what was last published")
    p_profile_show.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_profile_publish = profile_sub.add_parser(
        "publish", help="publish the profile and command manifest, then read them back")
    p_profile_publish.add_argument("--force", action="store_true",
                                   help="publish even when the stored content hash matches")
    p_profile_publish.add_argument("--catalogue",
                                   help="read the host command catalogue from this file")
    p_profile_publish.add_argument("--only", choices=("profile", "commands"),
                                   help="publish one configured target instead of both")
    p_profile_publish.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_profile.set_defaults(func=cmd_profile, profile_cmd="show")

    p_route = sub.add_parser(
        "route", help="which profile (and, when configured, model) a turn uses")
    p_route.add_argument("conversation", nargs="?", default="",
                         help="a conversation: concord:<community>:<channel>, "
                              "iris:<chat id>, a peer hex/npub or a marmot group id; "
                              "omit for the whole table")
    p_route.add_argument("--plane", default="", choices=("", *PLANES),
                         help="ask for a plane directly, when the store cannot say")
    p_route.add_argument("--check", action="store_true",
                         help="exit 1 unless every profile and model rule can be loaded")
    p_route.add_argument("--json", action="store_true")
    p_route.set_defaults(func=cmd_route)
    p_ngit = sub.add_parser("ngit", help="ngit bridge: issues as work, PRs signalled in the channel")
    ngit_sub = p_ngit.add_subparsers(dest="ngit_cmd", required=True)

    p_ngit_sync = ngit_sub.add_parser("sync", help="one pass: issues in, PR news out")
    p_ngit_sync.add_argument("--channel", default=None,
                             help="the channel's conversation, concord:<community>:<channel>")
    p_ngit_sync.add_argument("--repository", default=None,
                             help="an `ngit.repositories` entry, for a checkout watched"
                                  " without a channel (alternatives: --channel)")
    p_ngit_sync.add_argument("--repo", default=None,
                             help="checkout override (default: the mapping's path)")
    p_ngit_sync.add_argument("--board", default=None,
                             help="board slug override (default: the mapping's board)")
    p_ngit_sync.add_argument("--assignee", default=None,
                             help="profile a ready task is dispatched to (default: ngit.assignee)")
    p_ngit_sync.add_argument("--since", type=int, default=None,
                             help="epoch floor for PR events (default: the stored cursor)")
    p_ngit_sync.add_argument("--recreate", action="store_true",
                             help="recreate a task that was deleted by hand")
    p_ngit_sync.add_argument("--dry-run", action="store_true",
                             help="report what would happen; write nothing, send nothing")
    p_ngit_sync.add_argument("--socket", default=None, help="daemon socket override")
    p_ngit_sync.add_argument("--json", action="store_true")
    p_ngit_sync.set_defaults(func=cmd_ngit)

    p_ngit_reconcile = ngit_sub.add_parser(
        "reconcile",
        help="apply a verdict the pass's cursor has gone past to the card parked on it")
    p_ngit_reconcile.add_argument("--channel", default=None,
                                  help="the channel's conversation, concord:<community>:<channel>")
    p_ngit_reconcile.add_argument("--repository", default=None,
                                  help="an `ngit.repositories` entry instead of a channel")
    p_ngit_reconcile.add_argument("--repo", default=None,
                                  help="checkout override (default: the mapping's path)")
    p_ngit_reconcile.add_argument("--board", default=None,
                                  help="board slug override (default: the mapping's board)")
    p_ngit_reconcile.add_argument(
        "--assignee", default=None,
        help="profile a changes-requested fix card is dispatched to (default:"
             " ngit.review_fix_assignee, else ngit.assignee)")
    p_ngit_reconcile.add_argument("--dry-run", action="store_true",
                                  help="name every card that would move, and why; write nothing")
    p_ngit_reconcile.add_argument("--json", action="store_true")
    p_ngit_reconcile.set_defaults(func=cmd_ngit)

    p_ngit_audit = ngit_sub.add_parser(
        "audit", help="every open PR root on a channel's relays, linked or unlinked")
    p_ngit_audit.add_argument("--channel", default=None,
                              help="the channel's conversation, concord:<community>:<channel>")
    p_ngit_audit.add_argument("--repository", default=None,
                              help="an `ngit.repositories` entry, for a checkout watched"
                                   " without a channel")
    p_ngit_audit.add_argument("--all", action="store_true",
                              help="audit every channel `concord.projects` maps, and every"
                                   " `ngit.repositories` entry")
    p_ngit_audit.add_argument("--repo", default=None,
                              help="checkout override (default: the mapping's path)")
    p_ngit_audit.add_argument("--board", default=None,
                              help="board slug override (default: the mapping's board)")
    p_ngit_audit.add_argument("--assignee", default=None,
                              help="profile a ready task is dispatched to (default:"
                                   " ngit.assignee)")
    p_ngit_audit.add_argument("--since", type=int, default=0,
                              help="epoch floor for the relay read (default 0: every root)")
    p_ngit_audit.add_argument("--json", action="store_true")
    p_ngit_audit.set_defaults(func=cmd_ngit)

    p_ngit_answer = ngit_sub.add_parser(
        "answer", help="yes or no for an issue or PR held for a human")
    p_ngit_answer.add_argument("ref", help="the task id, or the issue/PR nevent")
    verdict = p_ngit_answer.add_mutually_exclusive_group(required=True)
    verdict.add_argument("--yes", action="store_true", help="queue it: the task becomes ready")
    verdict.add_argument("--no", dest="no", action="store_true",
                         help="leave it out: the task stays blocked")
    p_ngit_answer.add_argument("--by", required=True,
                               help="npub of the person answering (must be trusted)")
    p_ngit_answer.add_argument("--reason", default="", help="why, for a no")
    p_ngit_answer.add_argument("--json", action="store_true")
    p_ngit_answer.set_defaults(func=cmd_ngit)

    p_ngit_merge = ngit_sub.add_parser(
        "merge-check", help="what a merge requires: the PR's card is in review or done")
    p_ngit_merge.add_argument("pr", help="the PR's event id, nevent, or short id")
    p_ngit_merge.add_argument("--card", action="append", default=[],
                              help="a card named by a commit trailer (repeatable)")
    p_ngit_merge.add_argument("--repo", default=None,
                              help="checkout whose board owns the cards (for the mapping)")
    p_ngit_merge.add_argument("--board", default=None, help="board slug override")
    p_ngit_merge.add_argument("--json", action="store_true")
    p_ngit_merge.set_defaults(func=cmd_ngit)

    p_ngit_applied = ngit_sub.add_parser(
        "applied", help="publish the kind-1631 that makes a merged PR read applied")
    p_ngit_applied.add_argument(
        "pr", help="the proposal: event id (hex, full or a prefix ngit resolves) or nevent")
    p_ngit_applied.add_argument(
        "--commit", required=True,
        help="the full 40-character commit on the target branch that the push left")
    p_ngit_applied.add_argument(
        "--repo", default=None, help="checkout override (default: the current directory)")
    p_ngit_applied.add_argument(
        "--nsec-file", default=None,
        help="sign with this key file instead of the gateway identity")
    p_ngit_applied.add_argument(
        "--dry-run", action="store_true",
        help="print the event it would publish; publish nothing")
    p_ngit_applied.set_defaults(func=cmd_ngit)

    p_ngit_closed = ngit_sub.add_parser(
        "closed", help="close a proposal (kind-1632) with the repository `a` tag")
    p_ngit_closed.add_argument(
        "pr", help="the proposal: event id (hex, full or a prefix ngit resolves) or nevent")
    p_ngit_closed.add_argument(
        "--reason", default="",
        help="one line saying why: `closed` alone reads as rejected")
    p_ngit_closed.add_argument(
        "--repo", default=None, help="checkout override (default: the current directory)")
    p_ngit_closed.add_argument(
        "--nsec-file", default=None,
        help="sign with this key file instead of the gateway identity")
    p_ngit_closed.add_argument(
        "--dry-run", action="store_true",
        help="print the event it would publish; publish nothing")
    p_ngit_closed.set_defaults(func=cmd_ngit)

    p_ngit_resolved = ngit_sub.add_parser(
        "resolved",
        help="publish the kind-1631 that resolves the issue a card's merge answered")
    p_ngit_resolved.add_argument(
        "issue", nargs="?", default="",
        help="the issue: event id or nevent (omit with --card, which names it in the store)")
    p_ngit_resolved.add_argument(
        "--card", default="",
        help="the card whose linked issue is resolved (the ngit_links row, never the body)")
    p_ngit_resolved.add_argument(
        "--pr", default="",
        help="the proposal the merge landed, named in the record's content")
    p_ngit_resolved.add_argument(
        "--commit", required=True,
        help="the full 40-character commit on the target branch that the push left")
    p_ngit_resolved.add_argument(
        "--repo", default=None, help="checkout override (default: the current directory)")
    p_ngit_resolved.add_argument(
        "--nsec-file", default=None,
        help="sign with this key file instead of the gateway identity")
    p_ngit_resolved.add_argument(
        "--dry-run", action="store_true",
        help="print the event it would publish; publish nothing")
    p_ngit_resolved.set_defaults(func=cmd_ngit)

    p_ngit_link = ngit_sub.add_parser(
        "link",
        help="publish the issue<->PR references: on the issue, and on the proposal")
    p_ngit_link.add_argument(
        "--pr", required=True,
        help="the proposal: event id (hex, full or a prefix ngit resolves) or nevent")
    p_ngit_link.add_argument(
        "--card", action="append", default=[],
        help="a card the proposal's commits name (repeatable): its linked issue is what the"
             " proposal answers")
    p_ngit_link.add_argument(
        "--repo", default=None, help="checkout override (default: the current directory)")
    p_ngit_link.add_argument(
        "--nsec-file", default=None,
        help="sign with this key file instead of the gateway identity")
    p_ngit_link.add_argument(
        "--dry-run", action="store_true",
        help="print the comments it would publish; publish nothing")
    p_ngit_link.set_defaults(func=cmd_ngit)

    p_preview = sub.add_parser(
        "preview", help="PR preview environments: build, inspect, clean, list, serve")
    preview_sub = p_preview.add_subparsers(dest="preview_cmd", required=True)

    def add_preview_target(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--channel", default=None,
                            help="the channel's conversation, concord:<community>:<channel>")
        parser.add_argument("--repository", default=None,
                            help="an `ngit.repositories` entry instead of a channel")
        parser.add_argument("--repo", default=None,
                            help="checkout override (default: the mapping's path)")

    p_preview_build = preview_sub.add_parser(
        "build", help="build the static preview for a PR tip and post the link on its card")
    p_preview_build.add_argument("pr", help="the PR's event id, nevent, or short id")
    add_preview_target(p_preview_build)
    p_preview_build.add_argument("--no-announce", action="store_true",
                                 help="build and store the preview without commenting on "
                                      "the PR's card")
    p_preview_build.add_argument("--force", action="store_true",
                                 help="build even when the PR is closed, merged or declined")
    p_preview_build.add_argument("--json", action="store_true")
    p_preview_build.set_defaults(func=cmd_preview)

    p_preview_inspect = preview_sub.add_parser(
        "inspect", help="show one PR preview: status, tip, URL (only while ready), log tail")
    p_preview_inspect.add_argument("pr", help="the PR's event id, nevent, or short id")
    add_preview_target(p_preview_inspect)
    p_preview_inspect.add_argument("--json", action="store_true")
    p_preview_inspect.set_defaults(func=cmd_preview)

    p_preview_clean = preview_sub.add_parser(
        "clean", help="remove a PR's preview files and mark it removed")
    p_preview_clean.add_argument("pr", help="the PR's event id, nevent, or short id")
    add_preview_target(p_preview_clean)
    p_preview_clean.add_argument("--json", action="store_true")
    p_preview_clean.set_defaults(func=cmd_preview)

    p_preview_list = preview_sub.add_parser("list", help="list every stored preview")
    p_preview_list.add_argument("--status", default=None,
                                help="only previews in this state (ready, failed, removed, …)")
    p_preview_list.add_argument("--json", action="store_true")
    p_preview_list.set_defaults(func=cmd_preview)

    p_preview_serve = preview_sub.add_parser(
        "serve", help="run the static preview HTTP server (loopback by default)")
    p_preview_serve.add_argument("--listen", default=None,
                                 help="host:port override (default: ngit.previews_listen)")
    p_preview_serve.add_argument("-v", "--verbose", action="store_true")
    p_preview_serve.set_defaults(func=cmd_preview)

    p_deps = sub.add_parser(
        "deps", help="dependency proposals: scan, gate and push a pr/deps-* branch")
    deps_sub = p_deps.add_subparsers(dest="deps_cmd", required=True)
    p_deps_run = deps_sub.add_parser("run", help="one run over every configured repository")
    p_deps_run.add_argument("--dry-run", action="store_true",
                            help="report what would be proposed; push nothing, record nothing")
    p_deps_run.add_argument("--repo", default=None,
                            help="only this repository (a deps.repositories name)")
    p_deps_run.set_defaults(func=cmd_deps)
    p_deps_dry = deps_sub.add_parser("dry-run", help="same as `deps run --dry-run`")
    p_deps_dry.add_argument("--repo", default=None,
                            help="only this repository (a deps.repositories name)")
    p_deps_dry.set_defaults(func=cmd_deps)

    p_control = sub.add_parser("control", help="where confirmations go, and who is trusted")
    p_control.add_argument("--json", action="store_true")
    p_control.set_defaults(func=cmd_control)

    p_concord = sub.add_parser(
        "concord", help="concord invites: what is held, accepting one, and channel ids")
    p_concord.add_argument("invite", nargs="?", default=None,
                           help="invite id (or community id) to accept, or `channels` to "
                                "list the channel ids every joined community grants; "
                                "omit to list invites")
    p_concord.add_argument("--held", action="store_true",
                           help="list only the invites waiting for a human")
    p_concord.add_argument("--community", default=None,
                           help="with `channels`: only this community id")
    p_concord.add_argument("-n", "--limit", type=int, default=20)
    p_concord.add_argument("--json", action="store_true")
    p_concord.set_defaults(func=cmd_concord)

    sub.add_parser("replay-skip",
                   help="record a handover: the pending backlog is already answered"
                   ).set_defaults(func=cmd_replay_skip)

    p_policy = sub.add_parser("policy-test", help="ask the policy engine what it would do")
    p_policy.add_argument("--sender", required=True)
    p_policy.add_argument("--kind", type=int, default=14)
    p_policy.add_argument("--mention", action="store_true")
    p_policy.add_argument("--dm", action="store_true")
    p_policy.add_argument("--event-id", default=None)
    p_policy.add_argument("--text", default=None,
                          help="message text, so the echo rule can be exercised")
    p_policy.add_argument("--bot", action="store_true",
                          help="judge the sender as a bot peer (kind-0 bot: true)")
    p_policy.add_argument("--plane", default="",
                          help="the plane the event would arrive on: nip17, nip01, nip04, "
                               "concord, marmot or iris (rules scoped to a plane need it)")
    p_policy.set_defaults(func=cmd_policy_test)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
