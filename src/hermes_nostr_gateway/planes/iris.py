"""Iris Chat plane: a *proxy* for the ``iris`` CLI, never a second NDR implementation.

Iris Chat (https://irischat.org/) speaks Nostr Double Ratchet: a profile owns its own
identity, device keys, ratchet state, invites and group sender keys, and the ``iris``
command line owns all of it. Reimplementing any part of that here would be a second
writer for one profile and a second implementation to keep in step. So, like the Marmot
plane and wn-agent, this module owns only the wire between the gateway and the binary:

* ``iris --json listen`` streams new message rows as NDJSON; each inbound message
  becomes an ordinary ``Inbound`` row on plane ``iris`` and goes through the same policy
  as every other plane.
* ``iris --json send`` is the outbound path. Iris has no reply threading in its CLI, so
  ``reply_to`` is recorded but not transmitted.
* ``iris --json service run`` keeps the profile online as the single owner of the data
  directory. The worker attaches to a service already running for that profile and
  starts one when none is (``iris.manage_service: false`` turns the second half off).

What it deliberately does not do:

* **No decryption, ratchet or identity work.** The profile's keys and state stay in the
  Iris data directory, which is a *separate* Iris identity — never this gateway's Nostr
  key (``identity.secret_file``), and never a person's own Iris profile.
* **No ``iris link``/device or invite management.** An invite is exchanged once by the
  operator (``iris invite create --full``), and the resulting chat appears here as an
  ordinary conversation.
* **No read receipts.** Reading or listening does not mark a message seen in Iris, and
  this plane does not call ``iris seen``: the gateway's own contract is that receipts
  leak presence and stay out of scope.
* **No attachments.** Iris attachments are Hashtree links; the gateway's media plane
  is Blossom/NIP-92, so only the message text travels today.

Conversations are namespaced ``iris:<chat_id>`` because a direct Iris chat id is the
peer's 64-hex pubkey and would otherwise be indistinguishable from a NIP-17 DM peer.
Group chats are ``iris:group:<group_id>``. The sender policy sees is the Iris owner
pubkey (hex) — for a direct chat that is the chat id; for a group message the author is
resolved from the chat's member list by display name.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import random
import shutil
import time
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from .. import addressing
from ..crypto import CryptoError, normalize_pubkey
from ..policy import Policy
from ..store import Inbound, Store

log = logging.getLogger("hng.plane.iris")

PLANE = "iris"
CHAT_PREFIX = "iris:"
GROUP_CHAT_PREFIX = "group:"
#: Iris's CHAT_MESSAGE_KIND (the inner rumor kind), the same shape a NIP-17 DM uses.
APP_MESSAGE_KIND = 14
DEFAULT_BINARY = "iris"
REQUEST_TIMEOUT_S = 45.0
SEND_TIMEOUT_S = 60.0
SERVICE_START_TIMEOUT_S = 30.0
#: Group member display-name resolution is cached for a few minutes; a rename is
#: uncommon and a stale cache only makes an unattributable message wait for expiry.
GROUP_CACHE_S = 300.0
MAX_FRAME_BYTES = 4 * 1024 * 1024

MessageHandler = Callable[[dict[str, Any]], Awaitable[None] | None]


class IrisError(RuntimeError):
    """A CLI or service failure, carrying whether a retry could plausibly help."""

    def __init__(self, message: str, *, code: str = "iris_error", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def is_iris_conversation(target: str | None) -> bool:
    """Whether a conversation/target string is addressed to this plane."""
    return str(target or "").strip().lower().startswith(CHAT_PREFIX)


def conversation_for(chat_id: str) -> str:
    """The conversation id stored for an Iris chat (no double prefix)."""
    chat = str(chat_id or "").strip()
    if chat.lower().startswith(CHAT_PREFIX):
        chat = chat[len(CHAT_PREFIX):].strip()
    return f"{CHAT_PREFIX}{chat}"


def _classify(message: str) -> str:
    lowered = message.lower()
    if "cannot connect to iris service" in lowered or "connection closed" in lowered:
        return "service_unavailable"
    if "create or restore a profile first" in lowered:
        return "no_account"
    if "chat not found" in lowered or "invalid chat id" in lowered:
        return "bad_target"
    if "group not found" in lowered or "group id" in lowered:
        return "bad_target"
    if "timed out" in lowered or "timeout" in lowered:
        return "timeout"
    return "iris_error"


def _looks_hex(value: str) -> bool:
    try:
        bytes.fromhex(value)
    except ValueError:
        return False
    return True


def _hex64(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    if len(text) == 64 and _looks_hex(text):
        return text
    return None


class IrisControl:
    """The ``iris`` CLI as a subprocess: one JSON envelope per command, plus streams."""

    def __init__(
        self,
        binary: str | Path = DEFAULT_BINARY,
        data_dir: str | Path = "",
        *,
        request_timeout: float = REQUEST_TIMEOUT_S,
    ):
        self.binary = str(Path(binary).expanduser())
        self.data_dir = Path(data_dir).expanduser()
        self.request_timeout = float(request_timeout)

    @property
    def env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["IRIS_DATA_DIR"] = str(self.data_dir)
        return env

    def _argv(self, args: list[str], *, background_flag: bool = True) -> list[str]:
        argv = [self.binary, "--json"]
        if background_flag:
            # The gateway/service owns sync; a one-shot command must not spawn a
            # second background sync process behind the profile lock.
            argv.append("--no-background-sync")
        argv.extend(args)
        return argv

    # -- envelopes -------------------------------------------------------
    @staticmethod
    def _parse_envelope(raw: bytes | str, *, stderr: str = "",
                        returncode: int | None = None) -> dict[str, Any]:
        """One ``iris --json`` envelope as a dict; error envelopes raise."""
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        stripped = text.strip()
        envelope: Any = None
        if stripped:
            try:
                envelope = json.loads(stripped)
            except json.JSONDecodeError:
                # Some builds may print diagnostics before the envelope; use the last
                # JSON-looking line rather than turning a useful error into "malformed".
                for line in reversed(stripped.splitlines()):
                    candidate = line.strip()
                    if not candidate.startswith("{"):
                        continue
                    try:
                        envelope = json.loads(candidate)
                    except json.JSONDecodeError:
                        continue
                    break
        if not isinstance(envelope, dict):
            detail = (stripped or stderr or "").strip()
            code = "cli_error" if returncode not in (None, 0) else "malformed_response"
            raise IrisError(
                detail[-300:] if detail else f"iris exited with code {returncode}",
                code=code, retryable=returncode not in (None, 0),
            )
        if envelope.get("status") == "error":
            message = str(envelope.get("error") or "iris command failed")
            code = _classify(message)
            raise IrisError(message, code=code,
                            retryable=code in ("service_unavailable", "timeout"))
        if envelope.get("status") != "ok":
            raise IrisError(f"iris answered with status {envelope.get('status')!r}",
                            code="malformed_response")
        return envelope

    @classmethod
    def _decode(cls, raw: bytes | str, *, stderr: str = "",
                returncode: int | None = None) -> dict[str, Any]:
        envelope = cls._parse_envelope(raw, stderr=stderr, returncode=returncode)
        data = envelope.get("data")
        return data if isinstance(data, dict) else {}

    def _run_sync(self, args: list[str], *, timeout: float | None = None) -> dict[str, Any]:
        import subprocess

        effective = self.request_timeout if timeout is None else float(timeout)
        try:
            proc = subprocess.run(
                self._argv(args), env=self.env, capture_output=True, text=True,
                timeout=effective, check=False,
            )
        except FileNotFoundError as exc:
            raise IrisError(f"iris binary not found: {self.binary}", code="binary_missing") from exc
        except subprocess.TimeoutExpired as exc:
            raise IrisError(f"iris {args[0]} timed out after {effective:.0f}s",
                            code="timeout", retryable=True) from exc
        except OSError as exc:
            raise IrisError(f"cannot run {self.binary}: {exc}", code="binary_missing") from exc
        return self._decode(proc.stdout, stderr=proc.stderr, returncode=proc.returncode)

    async def request(self, args: list[str], *, timeout: float | None = None) -> dict[str, Any]:
        effective = self.request_timeout if timeout is None else float(timeout)
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._argv(args), env=self.env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise IrisError(f"iris binary not found: {self.binary}", code="binary_missing") from exc
        except OSError as exc:
            raise IrisError(f"cannot run {self.binary}: {exc}", code="binary_missing") from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=effective)
        except asyncio.TimeoutError as exc:
            await terminate_process(proc)
            raise IrisError(f"iris {args[0]} timed out after {effective:.0f}s",
                            code="timeout", retryable=True) from exc
        return self._decode(out, stderr=(err or b"").decode("utf-8", "replace"),
                            returncode=proc.returncode)

    # -- typed helpers ---------------------------------------------------
    def whoami_sync(self, *, timeout: float = 15.0) -> dict[str, Any]:
        return self._run_sync(["whoami"], timeout=timeout)

    async def whoami(self) -> dict[str, Any]:
        return await self.request(["whoami"])

    async def chat_list(self) -> dict[str, Any]:
        return await self.request(["chat", "list"])

    async def read(self, chat: str, *, limit: int = 80) -> dict[str, Any]:
        return await self.request(["read", str(chat), "--limit", str(max(1, int(limit)))])

    async def group_show(self, group_id: str) -> dict[str, Any]:
        return await self.request(["group", "show", str(group_id)])

    async def send(self, chat: str, text: str) -> dict[str, Any]:
        return await self.request(["send", str(chat), "--", str(text)], timeout=SEND_TIMEOUT_S)

    async def service_status(self) -> dict[str, Any]:
        return await self.request(["service", "status"], timeout=10.0)

    async def service_stop(self, *, timeout: float = 3.0) -> dict[str, Any]:
        return await self.request(["service", "stop"], timeout=timeout)

    # -- long-lived processes -------------------------------------------
    async def start_service(self) -> asyncio.subprocess.Process:
        try:
            return await asyncio.create_subprocess_exec(
                self.binary, "--json", "service", "run", env=self.env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        except FileNotFoundError as exc:
            raise IrisError(f"iris binary not found: {self.binary}", code="binary_missing") from exc
        except OSError as exc:
            raise IrisError(f"cannot run {self.binary}: {exc}", code="binary_missing") from exc

    async def start_listen(self) -> asyncio.subprocess.Process:
        try:
            return await asyncio.create_subprocess_exec(
                *self._argv(["listen"]), env=self.env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        except FileNotFoundError as exc:
            raise IrisError(f"iris binary not found: {self.binary}", code="binary_missing") from exc
        except OSError as exc:
            raise IrisError(f"cannot run {self.binary}: {exc}", code="binary_missing") from exc

    async def await_service_ready(
        self, proc: asyncio.subprocess.Process, *, timeout: float = SERVICE_START_TIMEOUT_S
    ) -> dict[str, Any]:
        assert proc.stdout is not None
        try:
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise IrisError("iris service did not become ready in time",
                            code="timeout", retryable=True) from exc
        if not raw:
            code = await proc.wait()
            raise IrisError(
                f"iris service exited before ready (code {code})",
                code="service_failed", retryable=True,
            )
        envelope = self._decode(raw, returncode=0)
        if not envelope.get("ready"):
            raise IrisError(f"unexpected iris service ready record: {raw[:120]!r}",
                            code="malformed_response")
        return envelope

    async def listen_lines(self, proc: asyncio.subprocess.Process) -> AsyncIterator[dict[str, Any]]:
        """Yield decoded NDJSON envelopes from an already-started ``iris listen``."""
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            yield self._parse_envelope(line, returncode=0)


async def terminate_process(proc: asyncio.subprocess.Process | None, *, grace: float = 3.0) -> None:
    """SIGTERM, then SIGKILL if a child will not leave."""
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
        return
    except asyncio.TimeoutError:
        pass
    try:
        proc.kill()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except (asyncio.TimeoutError, ProcessLookupError):
        pass


def resolve_binary(configured: str | Path | None) -> str | None:
    """An absolute path to the ``iris`` executable, or None when it is not installed."""
    value = str(configured or "").strip() or DEFAULT_BINARY
    expanded = Path(value).expanduser()
    if expanded.parent != Path(".") or "/" in value:
        return str(expanded) if expanded.is_file() and os.access(expanded, os.X_OK) else None
    found = shutil.which(value)
    return found


class IrisPlane:
    """Inbound normalisation and outbound sends over one Iris profile."""

    def __init__(
        self,
        store: Store,
        policy: Policy,
        *,
        control: IrisControl,
        account_id: str,
        account_npub: str = "",
    ):
        self.store = store
        self.policy = policy
        self.control = control
        self.account_id = _hex64(account_id) or ""
        if not self.account_id:
            raise IrisError("iris account id must be a 64-hex pubkey", code="no_account")
        self.account_npub = str(account_npub or "")
        #: chat id -> (fetched_at, display-name casefold -> set of owner pubkeys)
        self._group_members: dict[str, tuple[float, dict[str, set[str]]]] = {}

    # -- inbound ---------------------------------------------------------
    async def handle(self, event: dict[str, Any]) -> Inbound | None:
        """Normalise one ``listen`` message row, or return None for what must not wake."""
        if not isinstance(event, dict):
            return None
        if event.get("is_outgoing"):
            return None  # our own send; the outbound row is written by `send`
        if str(event.get("kind") or "").strip().lower() == "system":
            return None  # membership/profile notices are not chat
        chat = str(event.get("chat_id") or "").strip()
        message_id = str(event.get("id") or "").strip()
        if not chat or not message_id:
            log.info("iris inbound ignored: missing chat_id or id")
            return None
        is_group = chat.lower().startswith(GROUP_CHAT_PREFIX)
        if is_group:
            if len(chat) <= len(GROUP_CHAT_PREFIX):
                log.info("iris inbound ignored: malformed group chat id")
                return None
            sender = await self._group_author(chat, message_id, event)
            if not sender:
                # A group message we cannot attribute to a member is not chat we may
                # score: guessing a key from a display name is how a stranger inherits
                # a member's authority. Recorded as a log line only, never a frame.
                log.warning("iris group message %s… ignored: sender not attributable",
                            message_id[:10])
                return None
            dm = False
        else:
            sender = _hex64(chat)
            if not sender:
                log.info("iris inbound ignored: direct chat id is not a pubkey")
                return None
            dm = True
        if sender == self.account_id:
            return None  # an own message the CLI did not flag as outgoing
        text = str(event.get("body") or "")
        _, words = addressing.split(text)
        decision = self.policy.decide(
            sender=sender, kind=APP_MESSAGE_KIND, mention=False, dm=dm,
            event_id=message_id, text=words, plane=PLANE,
        )
        if decision.duplicate:
            return None
        mode, content = addressing.resolve(text, decision)
        created = int(event.get("created_at_secs") or 0) or int(time.time())
        inbound = Inbound(
            id=message_id,
            wrapper_id=message_id,
            sender=sender,
            kind=APP_MESSAGE_KIND,
            created_at=created,
            content=content,
            conversation=conversation_for(chat),
            reply_to=None,
            plane=PLANE,
            reach=decision.reach,
            mode=mode,
            authority=decision.authority,
            rule=decision.rule,
            why=decision.why,
            blocked_reason=decision.blocked_reason,
            interval_s=decision.interval_s,
        )
        if not self.store.add(inbound):
            return None
        log.info("iris inbound %s… from %s… (%s/%s)", message_id[:10], sender[:10],
                 decision.reach, decision.authority)
        return inbound

    async def _group_author(self, chat: str, message_id: str,
                            event: dict[str, Any]) -> str | None:
        for key in ("author_owner_pubkey_hex", "author_pubkey_hex", "sender"):
            sender = _hex64(event.get(key))
            if sender:
                return sender
        author = str(event.get("author") or "").strip()
        # `listen` rows are thin (no author); `read` has the display name.
        try:
            page = await self.control.read(chat, limit=80)
        except IrisError as exc:
            log.info("iris group read failed for %s…: %s", chat[-16:], exc)
            page = {}
        for row in page.get("messages") or []:
            if not isinstance(row, dict) or str(row.get("id") or "") != message_id:
                continue
            for key in ("author_owner_pubkey_hex", "author_pubkey_hex", "sender"):
                sender = _hex64(row.get(key))
                if sender:
                    return sender
            author = str(row.get("author") or "").strip() or author
            break
        if not author:
            return None
        members = await self._members(chat)
        matches = members.get(author.casefold()) or set()
        if len(matches) == 1:
            return next(iter(matches))
        log.info("iris group message %s… author %r matched %d member(s)",
                 message_id[:10], author, len(matches))
        return None

    async def _members(self, chat: str) -> dict[str, set[str]]:
        now = time.time()
        cached = self._group_members.get(chat)
        if cached is not None and now - cached[0] < GROUP_CACHE_S:
            return cached[1]
        group_id = chat.split(":", 1)[1] if ":" in chat else chat
        try:
            info = await self.control.group_show(group_id)
        except IrisError as exc:
            log.info("iris group member lookup failed for %s…: %s", group_id[:12], exc)
            return cached[1] if cached is not None else {}
        by_name: dict[str, set[str]] = {}
        for member in info.get("members") or []:
            if not isinstance(member, dict):
                continue
            owner = _hex64(member.get("user_id") or member.get("owner_pubkey_hex"))
            name = str(member.get("name") or "").strip()
            if owner and name:
                by_name.setdefault(name.casefold(), set()).add(owner)
        self._group_members[chat] = (now, by_name)
        return by_name

    # -- outbound --------------------------------------------------------
    def parse_target(self, target: str | None) -> str:
        """Normalise an ``iris:`` target to the chat id the CLI expects."""
        text = str(target or "").strip()
        if not text.lower().startswith(CHAT_PREFIX):
            raise IrisError(f"{target!r} is not an iris conversation (use iris:<chat id>)",
                            code="invalid_target")
        chat = text[len(CHAT_PREFIX):].strip()
        if not chat:
            raise IrisError("iris target names no chat id", code="invalid_target")
        if chat.lower().startswith(GROUP_CHAT_PREFIX):
            group_id = chat[len(GROUP_CHAT_PREFIX):].strip()
            if not group_id:
                raise IrisError("iris group target names no group id", code="invalid_target")
            return f"{GROUP_CHAT_PREFIX}{group_id}"
        try:
            return normalize_pubkey(chat)
        except CryptoError as exc:
            raise IrisError(str(exc), code="invalid_target") from exc

    async def send(
        self,
        target: str,
        text: str,
        *,
        reply_to: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        chat = self.parse_target(target)
        body = str(text or "")
        if not body.strip():
            raise IrisError("nothing to send: text is empty", code="bad_request")
        result = await self.control.send(chat, body)
        message_id = str(result.get("id") or "").strip()
        if not message_id:
            raise IrisError("iris accepted the send but returned no message id",
                            code="no_message_id")
        created = int(result.get("created_at_secs") or 0) or int(time.time())
        row = Inbound(
            id=message_id, wrapper_id=message_id, sender=self.account_id,
            kind=APP_MESSAGE_KIND, created_at=created, content=body,
            conversation=conversation_for(chat), reply_to=reply_to, plane=PLANE,
            reach="sent", authority="self", rule="outbound", why="sent by us",
        )
        self.store.add(row)
        # With the write-behind writer attached the row is queued, so flush before the
        # ack: otherwise our own send would read as pending until the next tick.
        await self.store.flush()
        self.store.mark_delivered([message_id])
        log.info("iris sent %s… to %s…", message_id[:10], chat[-16:])
        return {
            "chat": chat,
            "conversation": conversation_for(chat),
            "message_id": message_id,
            "delivery": str(result.get("delivery") or ""),
            "idempotency_key": idempotency_key,
        }


class IrisWorker:
    """``iris --json listen`` as a long-lived stream, with the profile's service kept up.

    The worker attaches to an ``iris service run`` that is already online for the data
    directory, and (when ``manage_service`` is true) starts one itself when none is
    running. A service that was external and then vanished gets a few seconds to come
    back before the gateway takes over — the common case is a systemd restart, not an
    operator abandoning the profile.
    """

    def __init__(
        self,
        plane: IrisPlane,
        *,
        manage_service: bool = True,
        base_delay: float = 2.0,
        max_delay: float = 60.0,
    ):
        self.plane = plane
        self.manage_service = bool(manage_service)
        self.base_delay = float(base_delay)
        self.max_delay = float(max_delay)
        self.connected = False
        self.connected_at: int | None = None
        self.events = 0
        self.reconnects = 0
        self.last_error: str | None = None
        self.service_mode = "off"
        self.service_pid: int | None = None
        self.service_starts = 0
        self.service_last_error: str | None = None
        self._last_service_mode: str | None = None
        self._stop = asyncio.Event()
        self._service_proc: asyncio.subprocess.Process | None = None
        self._listen_proc: asyncio.subprocess.Process | None = None

    def stop(self) -> None:
        self._stop.set()

    @property
    def relay(self) -> str:
        return PLANE

    async def run(self, on_message: MessageHandler) -> None:
        attempt = 0
        try:
            while not self._stop.is_set():
                if not await self._ensure_service():
                    attempt += 1
                    if not await self._backoff(attempt):
                        break
                    continue
                try:
                    proc = await self.plane.control.start_listen()
                    self._listen_proc = proc
                    async for envelope in self.plane.control.listen_lines(proc):
                        command = str(envelope.get("command") or "")
                        data = envelope.get("data") or {}
                        if command == "listen" and data.get("ready"):
                            if not self.connected:
                                self.connected = True
                                self.connected_at = int(time.time())
                                log.info("iris listen ready (profile %s…)",
                                         self.plane.account_id[:10])
                            attempt = 0
                            continue
                        if command == "message":
                            self.events += 1
                            outcome = on_message(data if isinstance(data, dict) else {})
                            if inspect.isawaitable(outcome):
                                await outcome
                            continue
                        log.debug("iris listen record %s ignored", command or "(none)")
                    code = await proc.wait()
                    raise IrisError(f"iris listen exited (code {code})",
                                    code="listen_exited", retryable=True)
                except asyncio.CancelledError:
                    raise
                except IrisError as exc:
                    self.last_error = f"{exc.code}: {exc}"[:300]
                    log.warning("iris listen failed (%s), reconnecting", self.last_error)
                except Exception as exc:  # noqa: BLE001 - the worker must not die silently
                    self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                    log.exception("iris worker error")
                finally:
                    self.connected = False
                    await self._terminate_listen()
                if self._stop.is_set():
                    break
                self.reconnects += 1
                attempt += 1
                if not await self._backoff(attempt):
                    break
        finally:
            self.connected = False
            await self._terminate_listen()
            await self._stop_service()

    async def _ensure_service(self) -> bool:
        # A service we started is still ours while its process is alive.
        if self._service_proc is not None:
            if self._service_proc.returncode is None:
                self.service_mode = "managed"
                self.service_pid = self._service_proc.pid
                return True
            self._service_proc = None
            self.service_mode = "off"
            self.service_pid = None
        try:
            status = await self.plane.control.service_status()
        except IrisError as exc:
            if exc.code != "service_unavailable":
                self.service_last_error = str(exc)[:300]
                log.warning("iris service status failed (%s)", exc)
                if exc.code in ("binary_missing", "no_account"):
                    return False
            status = {}
        if status.get("running"):
            self.service_mode = "external"
            self.service_pid = int(status.get("pid") or 0) or None
            self._last_service_mode = "external"
            self.service_last_error = None
            return True
        if self._last_service_mode == "external" and self.manage_service:
            # A service we merely attached to disappeared. Give a supervisor restart a
            # moment before claiming the profile ourselves.
            for _ in range(3):
                if self._stop.is_set():
                    return False
                await asyncio.sleep(1.0)
                try:
                    status = await self.plane.control.service_status()
                except IrisError:
                    continue
                if status.get("running"):
                    self.service_mode = "external"
                    self.service_pid = int(status.get("pid") or 0) or None
                    self.service_last_error = None
                    return True
        if not self.manage_service:
            self.service_mode = "off"
            self.service_last_error = ("no iris service is running for this profile "
                                       "(iris.manage_service is false)")
            return False
        try:
            proc = await self.plane.control.start_service()
            self._service_proc = proc
            await self.plane.control.await_service_ready(proc)
        except IrisError as exc:
            self.service_last_error = str(exc)[:300]
            log.warning("iris service failed to start (%s)", exc)
            await self._terminate_service_proc()
            return False
        self.service_mode = "managed"
        self.service_pid = proc.pid
        self.service_starts += 1
        self.service_last_error = None
        self._last_service_mode = "managed"
        log.info("iris service started (pid %s)", proc.pid)
        return True

    async def _backoff(self, attempt: int) -> bool:
        """Sleep before the next try; False when stop was requested during the wait."""
        if self._stop.is_set():
            return False
        delay = min(self.max_delay, self.base_delay * (2 ** max(0, attempt - 1)))
        delay *= 0.5 + random.random() / 2  # jitter, not a thundering herd
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=delay)
            return False
        except asyncio.TimeoutError:
            return True

    async def _terminate_listen(self) -> None:
        proc, self._listen_proc = self._listen_proc, None
        await terminate_process(proc)

    async def _terminate_service_proc(self) -> None:
        proc, self._service_proc = self._service_proc, None
        if proc is None:
            return
        if proc.returncode is None:
            await terminate_process(proc)
        if self.service_mode == "managed":
            self.service_mode = "off"
            self.service_pid = None

    async def _stop_service(self) -> None:
        if self._service_mode_managed():
            try:
                await self.plane.control.service_stop()
            except IrisError:
                pass
        await self._terminate_service_proc()
        self.service_mode = "off"
        self.service_pid = None

    def _service_mode_managed(self) -> bool:
        return (self.service_mode == "managed" and self._service_proc is not None
                and self._service_proc.returncode is None)

    def stats(self) -> dict[str, Any]:
        return {
            "plane": PLANE,
            "account": self.plane.account_id,
            "npub": self.plane.account_npub,
            "data_dir": str(self.plane.control.data_dir),
            "binary": self.plane.control.binary,
            "connected": self.connected,
            "connected_at": self.connected_at,
            "events": self.events,
            "reconnects": self.reconnects,
            "last_error": self.last_error,
            "service": {
                "mode": self.service_mode,
                "pid": self.service_pid,
                "starts": self.service_starts,
                "manage_service": self.manage_service,
                "last_error": self.service_last_error,
            },
        }
