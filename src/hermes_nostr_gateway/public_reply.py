"""Public replies: a mention is answered in public, in the thread that asked.

The mention plane could see a public note that named this identity and had nowhere to put
the answer: a mention's conversation was the literal `mention`, `_dispatch_send` fell
through to the NIP-17 branch, and the wrap build failed. This module owns the two shapes
that answer is published in — a NIP-10 kind-1 reply to a note, and a NIP-22 kind-1111
comment answering a comment — and the conversation form that routes one to them.

Why the conversation is the thread
----------------------------------
Hermes hands a final answer back with the *conversation* it was asked in, which is the
daemon's routing key. `nip01:<root event id>` names the thread, not the person: two comments
in one thread share it, so a turn's session and the answer's home are the same question.
A pubkey-shaped conversation keeps its meaning too — that branch is still a DM.

The parent always comes from the store, never from the conversation. A conversation says
which thread; only the stored row says which message was answered, and a comment answer
needs both (`E`/`K`/`P` for the root, `e`/`k`/`p` for the parent).
"""

from __future__ import annotations

from typing import Any, Mapping

from .planes.concord.write import KIND_COMMENT as COMMENT_KIND
from .planes.concord.write import Thread, thread_tags

#: The conversation prefix a public answer is addressed by.
CONVERSATION_PREFIX = "nip01:"

#: A NIP-10 note: the kind a mention arrives as, and the kind an answer to it is.
NOTE_KIND = 1


def conversation_for(root_id: str) -> str:
    """The conversation a public answer to `root_id`'s thread is addressed by."""
    return f"{CONVERSATION_PREFIX}{str(root_id or '').strip()}"


def is_public_conversation(value: str) -> bool:
    """True for a `nip01:<event id>` conversation — a public thread, not a person."""
    text = str(value or "").strip()
    return text.lower().startswith(CONVERSATION_PREFIX) and len(text) > len(CONVERSATION_PREFIX)


def root_of(conversation: str) -> str:
    """The thread root a public conversation names, or "" when it names none."""
    text = str(conversation or "").strip()
    if not is_public_conversation(text):
        return ""
    return text[len(CONVERSATION_PREFIX):]


def thread(row: Mapping[str, Any]) -> Thread | None:
    """The thread a stored inbound row is answered in, or None for a kind we do not answer.

    A kind-1 note is its own root and its own parent: the mention is the thread. A kind-1111
    comment stores its thread root in `reply_to` (the invariant `handle_channel` keeps too)
    and its root's kind and author beside it, because the root is usually a note this store
    never read. A comment with no recorded root has no thread to answer: guessing one would
    nest the answer under the nearest-looking event.
    """
    kind = int(row.get("kind") or 0)
    sender = str(row.get("sender") or "")
    ident = str(row.get("id") or "")
    if kind == NOTE_KIND:
        return Thread(root=ident, root_author=sender, root_kind=NOTE_KIND,
                      parent=ident, parent_author=sender, parent_kind=NOTE_KIND)
    if kind == COMMENT_KIND:
        root = str(row.get("reply_to") or "")
        if not root:
            return None
        return Thread(root=root, root_author=str(row.get("root_author") or ""),
                      root_kind=int(row.get("root_kind") or 0),
                      parent=ident, parent_author=sender, parent_kind=COMMENT_KIND)
    return None


def note_tags(thread: Thread) -> list[list[str]]:
    """NIP-10 tags for a kind-1 answer: `e` root, `e` reply, `p` the author.

    The two `e` tags carry the marked scheme rather than bare positions, which is what a
    reader that also has to place a reply *to a reply* uses: the root decides the thread,
    the reply decides what is indented under it. A top-level note is both, and naming it
    twice — once per role — is what keeps the answer a reply everywhere rather than
    sometimes a root.
    """
    author = thread.parent_author or thread.root_author
    tags: list[list[str]] = [["e", thread.root, "", "", "root"]]
    tags.append(["e", thread.parent or thread.root, "", "", "reply"])
    if author:
        tags.append(["p", author])
    return tags


def reply_shape(row: Mapping[str, Any]) -> tuple[int, list[list[str]]] | None:
    """`(kind, tags)` for the public answer to a stored row, or None when it is not answerable."""
    target = thread(row)
    if target is None:
        return None
    kind = int(row.get("kind") or 0)
    if kind == NOTE_KIND:
        return NOTE_KIND, note_tags(target)
    return COMMENT_KIND, thread_tags(target)
