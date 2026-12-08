"""nip01 plane: public mentions and watched feeds.

The failure mode here is a firehose, not a missing message: kind 1 at volume into an
LLM costs money and attention. So this plane knows *why* an event is interesting —
mentioned, watched author, keyword, hashtag — and hands that reason to the attention
policy, which decides immediate, digest or drop (spec §17).

Two kinds are answerable, and they are the two a public conversation is made of: a kind-1
note that names this identity, and a NIP-22 kind-1111 comment that p-tags it. A comment is
not a feed item — the words are addressed to somebody in a thread, not published to an
audience — so a 1111 is only interesting when it mentions us; there is no `feed:` reason
for one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .. import addressing, public_reply
from ..policy import Policy
from ..public_reply import COMMENT_KIND, NOTE_KIND
from ..store import Inbound, Store

#: The kinds this plane answers a mention in. `handle` stores the thread a public answer
#: is addressed by; which of the two shapes that answer takes is `public_reply`'s job.
MENTION_KINDS = {NOTE_KIND, COMMENT_KIND}

#: The NIP-34 kinds the ngit bridge links (`store.ngit_links.kind`). A comment whose root
#: is one of these is already read by the bridge, which answers it on the card; the daemon
#: answering it as well would file the same comment twice, once as a turn.
BRIDGE_ROOT_KINDS = (1618, 1621)


def _tag(event: dict, name: str) -> str:
    """The first value of tag `name`, or ""."""
    for tag in event.get("tags") or []:
        if tag and tag[0] == name and len(tag) > 1:
            return str(tag[1] or "")
    return ""


@dataclass
class FeedRule:
    name: str
    authors: set[str]
    keywords: tuple[str, ...] = ()
    hashtags: tuple[str, ...] = ()
    reach: str | None = None


def feed_rules(cfg: dict[str, Any] | list[dict[str, Any]] | None) -> list[FeedRule]:
    """Accept either the whole config or just the feeds list."""
    raw_rules = cfg.get("feeds") if isinstance(cfg, dict) else cfg
    rules = []
    for raw in raw_rules or []:
        rules.append(
            FeedRule(
                name=raw.get("name") or "feed",
                authors={a for a in raw.get("authors") or []},
                keywords=tuple(k.lower() for k in raw.get("keywords") or []),
                hashtags=tuple(h.lower().lstrip("#") for h in raw.get("hashtags") or []),
                reach=raw.get("reach"),
            )
        )
    return rules


class Nip01Plane:
    def __init__(self, store: Store, policy: Policy, me: str, rules: Iterable[FeedRule] = ()):
        self.store = store
        self.policy = policy
        self.me = me
        self.rules = list(rules)
        self.authors = sorted({a for r in self.rules for a in r.authors})

    # -- matching -------------------------------------------------------
    def mentions_me(self, event: dict) -> bool:
        return any(tag and tag[0] == "p" and len(tag) > 1 and tag[1] == self.me
                   for tag in event.get("tags", []))

    def matching_rule(self, event: dict) -> FeedRule | None:
        author = event.get("pubkey", "")
        content = (event.get("content") or "").lower()
        tags = event.get("tags") or []
        hashtags = {t[1].lower() for t in tags if t and t[0] == "t" and len(t) > 1}
        for rule in self.rules:
            if author in rule.authors:
                return rule
            if rule.keywords and any(k in content for k in rule.keywords):
                return rule
            if rule.hashtags and hashtags & set(rule.hashtags):
                return rule
        return None

    def why(self, event: dict) -> str | None:
        if self.mentions_me(event):
            return "mention"
        rule = self.matching_rule(event)
        return f"feed:{rule.name}" if rule else None

    def comment_root(self, event: dict) -> tuple[str, int, str]:
        """`(root id, root kind, root author)` for a NIP-22 comment.

        Uppercase `E`/`K`/`P` name the thread's root; a comment that carries neither `E`
        nor `e` hangs off nothing and is not answerable. `K`/`P` may be absent in the wild
        even though NIP-22 requires them, so 0/"" is the truth when nothing was said rather
        than a guess the answer would have to publish.
        """
        root = _tag(event, "E") or _tag(event, "e")
        try:
            root_kind = int(_tag(event, "K") or 0)
        except ValueError:  # a `K` that is not a number says nothing usable
            root_kind = 0
        return root, root_kind, _tag(event, "P")

    def bridge_owns(self, root: str) -> bool:
        """Whether the ngit bridge already reads this thread's root.

        The review bot publishes its verdicts as kind-1111 comments p-tagging the PR's
        maintainers — this identity among them — so every verdict would land on the board
        and as a mention turn without this. `ngit_links` is the bridge's own record that it
        owns a root. Both NIP-34 kinds are checked rather than the comment's `K`: the tag is
        the sender's claim, the link row is the link.
        """
        if not root:
            return False
        return any(self.store.ngit_link_for_source(kind, root) is not None
                   for kind in BRIDGE_ROOT_KINDS)

    # -- handling -------------------------------------------------------
    def handle(self, relay: str, event: dict) -> Inbound | None:
        kind = event.get("kind")
        if kind not in MENTION_KINDS:
            return None
        sender = event.get("pubkey", "")
        if sender == self.me:
            return None
        if kind == COMMENT_KIND:
            # A comment is addressed, never published to an audience: without the `p` tag
            # there is no reason to read it, and no `feed:` rule applies to one.
            reason = "mention" if self.mentions_me(event) else None
        else:
            reason = self.why(event)
        if reason is None:
            return None
        event_id = event.get("id") or ""
        root, root_kind, root_author = ("", 0, "")
        if kind == COMMENT_KIND:
            root, root_kind, root_author = self.comment_root(event)
            if self.bridge_owns(root):
                return None
        text = event.get("content", "")
        # The policy has to read the words, not the verb: a `/queue` prefix is a routing
        # request, and an echo of our own text must still compare equal to it (addressing.py).
        _, words = addressing.split(text)
        decision = self.policy.decide(
            sender=sender, kind=kind, mention=reason == "mention", event_id=event_id,
            text=words, plane="nip01",
        )
        if decision.duplicate:
            return None
        mode, content = addressing.resolve(text, decision)
        # A mention's conversation is the thread it was asked in, so the answer has somewhere
        # to go: `nip01:<root event id>` is what `_dispatch_send` routes to the public
        # publisher. A feed item is not answerable, and keeps its reason as its conversation.
        thread_root = root or event_id
        msg = Inbound(
            id=event_id,
            wrapper_id=event_id,
            sender=sender,
            kind=kind,
            created_at=int(event.get("created_at", 0)),
            content=content,
            conversation=(public_reply.conversation_for(thread_root)
                          if reason == "mention" else reason),
            # A comment's `reply_to` is its thread's root — the same invariant
            # `handle_channel` keeps — because that is what an answer needs to name.
            reply_to=(root or None) if kind == COMMENT_KIND
            else next((t[1] for t in event.get("tags", []) if t and t[0] == "e"), None),
            plane="nip01",
            reach=decision.reach,
            mode=mode,
            authority=decision.authority,
            rule=decision.rule,
            why=f"{decision.why}; {reason}",
            blocked_reason=decision.blocked_reason,
            interval_s=decision.interval_s,
            root_kind=root_kind or None,
            root_author=root_author,
        )
        return msg if self.store.add(msg) else None
