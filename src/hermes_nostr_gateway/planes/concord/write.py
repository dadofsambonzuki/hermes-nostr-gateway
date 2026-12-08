"""Concord write path (CORD-01/02/03): Channel and Guestbook publishes.

Restored from an earlier extraction (`pr/extract-adapter`). The identity is passed
in as `nostr_sdk.Keys` instead of being read from the environment inside each build
function (spec §18 review item 2). The reader stays read-only; everything that signs
lives here.

Envelope shape (CORD-01):
  wrap(1059, signed by the plane's derived stream key)
    content = nip44(plane_conv_key, seal)
    seal(20013, signed by the author's real key)
      content = nip44(plane_conv_key, rumor)

The plane conversation key is obtained by encrypting through the binding with
the derived stream keypair -- the same NIP-44 key CORD derives, with no local
cipher or ECDH.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, Iterable, Optional

import nostr_sdk as sdk
from websockets.asyncio.client import connect as ws_connect

from ... import crypto
from . import read as c
from .derive import GroupKey

#: A channel message: what a thread is rooted in, and what a flat answer is.
KIND_MESSAGE = 9
#: NIP-22 comment: a reply inside a thread. Armada buckets a channel's replies by the
#: uppercase `E` root this kind carries, so a kind-9 message is flat however it is tagged.
KIND_COMMENT = 1111


@dataclass(frozen=True)
class Thread:
    """Where a threaded answer belongs: the root it shares, and the message it answers.

    NIP-22 splits the two: uppercase `K`/`E`/`P` name the thread's root (what keeps one
    conversation one bucket) and lowercase `k`/`e`/`p` name the immediate parent (what the
    answer is actually replying to). All ids are *rumor* ids — the id a room's readers
    know a message by — never a wrap id.
    """

    root: str
    root_author: str = ""
    root_kind: int = KIND_MESSAGE
    parent: str = ""
    parent_author: str = ""
    parent_kind: int = KIND_COMMENT


def thread_tags(thread: Thread) -> list[list[str]]:
    """The NIP-22 tag set for an answer inside `thread`, in the order a client reads it.

    Uppercase `K`/`E`/`P` name the thread's root — the bucket one conversation is kept in —
    and lowercase `k`/`e`/`p` name the message actually answered. Shared with every writer
    that publishes a comment: a Concord room's thread and a public note's thread differ in
    what they carry *besides* these tags, never in these.

    A root whose kind nobody recorded gets no `K`. The alternative — inventing one — files
    the answer under a root kind the client would draw wrong, and an `E` alone still puts
    the answer in the right bucket.
    """
    tags: list[list[str]] = []
    if thread.root_kind > 0:
        tags.append(["K", str(thread.root_kind)])
    if thread.root_author:
        tags.append(["E", thread.root, "", thread.root_author])
        tags.append(["P", thread.root_author])
    else:
        # A root this store never read still gives the client its bucket; only the
        # author hint is missing, and an invented one would be worse than none.
        tags.append(["E", thread.root])
    parent = thread.parent or thread.root
    tags.append(["k", str(thread.parent_kind)])
    if thread.parent_author:
        tags.append(["e", parent, "", thread.parent_author])
        tags.append(["p", thread.parent_author])
    else:
        tags.append(["e", parent])
    return tags


def _compact(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _seal_and_wrap(rumor: dict[str, Any], gk: GroupKey, keys: sdk.Keys) -> dict[str, Any]:
    seal = crypto.sign_event({
        "kind": 20013,
        "content": gk.encrypt(_compact(rumor)),
        "tags": [],
        "created_at": rumor["created_at"],
    }, keys)
    stream_keys = sdk.Keys.parse(gk.sk_hex)
    return crypto.sign_event({
        "kind": 1059,
        "content": gk.encrypt(_compact(seal)),
        "tags": [["p", secrets.token_hex(32)]],
        "created_at": rumor["created_at"],
    }, stream_keys)


def build_channel_message(keys: sdk.Keys, invite: c.Invite, channel_id: str, text: str,
                          channel_key: Optional[str] = None, epoch: Optional[int] = None,
                          quote: Optional[tuple[str, str]] = None,
                          thread: Optional[Thread] = None,
                          created_at: Optional[int] = None) -> dict[str, Any]:
    """A channel message at a Channel's address: flat kind 9, or a threaded reply.

    ``quote`` is (rumor_id, author_hex): a NIP-C7 inline quote that stays in the channel
    timeline. ``thread`` publishes a NIP-22 kind-1111 comment instead, carrying the thread
    root in uppercase ``E``/``K``/``P`` and the message answered in lowercase ``e``/``k``/``p``
    — the shape a Concord client buckets and renders as one thread. The two are exclusive:
    a client drops an inline ``q`` from a thread reply, so a threaded answer carries none.
    """
    me = keys.public_key().to_hex()
    gk = c.channel_keys(invite, channel_id, channel_key, epoch)
    now = int(created_at or time.time())
    ch_epoch = int(invite.root_epoch if epoch is None else epoch)
    tags = [["channel", channel_id], ["epoch", str(ch_epoch)],
            ["ms", str(secrets.randbelow(1000))]]
    if thread:
        tags.extend(thread_tags(thread))
    elif quote:
        tags.append(["q", quote[0], "", quote[1]])
    rumor = {"kind": KIND_COMMENT if thread else KIND_MESSAGE, "pubkey": me,
             "content": text, "tags": tags, "created_at": now}
    rumor["id"] = crypto.event_id(rumor)
    wrap = _seal_and_wrap(rumor, gk, keys)
    return {"wrap": wrap, "rumor": rumor, "stream_pk": gk.pk}


def build_guestbook_join(keys: sdk.Keys, invite: c.Invite, creator_hex: str = "",
                         label: str = "", created_at: Optional[int] = None) -> dict[str, Any]:
    """Kind 3306 join at the Guestbook address (self-signed; the seal is the authority)."""
    me = keys.public_key().to_hex()
    gk = c.guestbook_key(invite)
    now = int(created_at or time.time())
    tags = [["ms", str(secrets.randbelow(1000))]]
    if creator_hex:
        tags.append(["invite", creator_hex, label])
    rumor = {"kind": 3306, "pubkey": me, "content": "join", "tags": tags, "created_at": now}
    rumor["id"] = crypto.event_id(rumor)
    return {"wrap": _seal_and_wrap(rumor, gk, keys),
            "rumor": rumor, "stream_pk": gk.pk}


async def join_guestbook(keys: sdk.Keys, invite: c.Invite) -> dict[str, str]:
    """Publish the Guestbook join for one invite: `{relay: outcome}`.

    Built and verified before it leaves the process, then published to the community's own
    relays — the invite arrives in our inbox (CORD-05 §6), but membership is announced
    where the community reads. One implementation, so a trusted auto-accept, a human's
    `hng concord <id>` and a retry all publish the same event shape.
    """
    built = build_guestbook_join(keys, invite)
    verify_envelope(built, c.guestbook_key(invite))
    return await publish(built["wrap"], invite.relays)


def verify_envelope(built: dict[str, Any], gk: GroupKey) -> None:
    """Cheap pre-flight: signatures verify and the rumor round-trips out of the wrap."""
    wrap, rumor = built["wrap"], built["rumor"]
    if wrap["pubkey"] != built["stream_pk"]:
        raise c.ConcordError("wrap author is not the plane's stream key")
    if not crypto.verify_event(wrap) or not crypto.verify_event(
            json.loads(gk.decrypt(wrap["content"]))):
        raise c.ConcordError("wrap or seal signature does not verify")
    back = c.open_wrap(gk, wrap)
    if back.get("id") != rumor["id"] or back.get("content") != rumor["content"]:
        raise c.ConcordError("rumor did not round-trip out of the wrap")


async def publish(event: dict[str, Any], relays: Iterable[str]) -> dict[str, str]:
    """Publish one signed event; returns {relay: outcome}."""
    results: dict[str, str] = {}

    async def one(relay: str) -> None:
        try:
            async with ws_connect(relay, open_timeout=12, ping_interval=20) as ws:
                await ws.send(json.dumps(["EVENT", event]))
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=12))
                    if msg[0] == "OK" and msg[1] == event["id"]:
                        results[relay] = "ok" if msg[2] else f"rejected: {msg[3][:120]}"
                        return
                    if msg[0] in ("NOTICE", "CLOSED", "AUTH"):
                        results[relay] = "auth-required" if msg[0] == "AUTH" else \
                            f"{msg[0]}: {str(msg[1])[:120]}"
                        return
        except Exception as exc:                     # noqa: BLE001 - per-relay failure
            results[relay] = f"{type(exc).__name__}: {exc}"

    await asyncio.gather(*(one(r) for r in relays))
    return results
