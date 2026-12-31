"""The browser page a packaged deployment opens on: status and setup in one place.

The gateway has no network listener by design — its control socket is NDJSON over a 0600
AF_UNIX socket with a SO_PEERCRED check, and every operator verb talks to that socket. A
packaged app still has to open in a browser, and an Umbrel user has no shell to type `hng`
into, so this is the one HTTP surface: a small server a package puts behind its app proxy.

* ``GET /`` — the page: the same health frame ``hng health --json`` returns (verdict,
  summary, per-plane counters, per-relay verdicts), the gateway's own npub, whether the
  Hermes home it is mounted with already carries the Nostr plugin, and the trusted
  operator npubs.
* ``GET /health.json`` — the health frame itself, for a script or a monitor.
* ``POST /setup`` — the one write: the operator npubs, saved into ``groups.operator`` in
  the config file. Nothing else in the config is edited.

Nothing secret is readable through it: the identity key, the rest of the config and the
store are never rendered, and ``/health.json`` carries only what ``hng health --json``
prints.

When ``HNG_WEB_PASSWORD`` is set, every route requires HTTP Basic auth first
(``HNG_WEB_USERNAME``, default ``admin``), compared in constant time. The packaged app
always sets it from Umbrel's per-install ``APP_PASSWORD``: the shared Docker network is
untrusted, so a peer app container can reach this port directly even though Umbrel's app
gateway login guards the browser route — and the setting this page edits is the gateway's
own trust boundary. With the variable unset (a local ``hng web``, loopback by default)
the page is open as before. On top of the login, the form carries a per-process CSRF
token, so a cross-site post cannot be the thing that edits the operator list.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import html
import json
import logging
import os
import secrets
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import parse_qs, unquote, urlsplit

import yaml

from .crypto import CryptoError, npub_decode, npub_encode
from .health import human_age

log = logging.getLogger("hng.status_page")

DEFAULT_LISTEN = "127.0.0.1:8099"
DEFAULT_WEB_USERNAME = "admin"
ENV_WEB_USERNAME = "HNG_WEB_USERNAME"
ENV_WEB_PASSWORD = "HNG_WEB_PASSWORD"
_BASIC_CHALLENGE = 'Basic realm="Hermes Nostr Gateway", charset="UTF-8"'

#: A request line plus headers bigger than this is refused without parsing further.
_MAX_HEAD = 16 * 1024
#: The setup form carries a few npubs, never a file.
_MAX_BODY = 16 * 1024
_READ_TIMEOUT_S = 5.0

_REASONS = {
    200: "OK",
    303: "See Other",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    500: "Internal Server Error",
    503: "Service Unavailable",
}

#: Where a directory plugin lands under a Hermes home (the catalog's `nostr` entry).
_PLUGIN_MARKERS = ("plugin.yaml", "adapter.py")


def parse_listen(value: str = "") -> tuple[str, int]:
    """``host:port`` for ``hng web``; loopback by default."""
    text = str(value or "").strip() or DEFAULT_LISTEN
    host, sep, port_text = text.rpartition(":")
    if not sep or not host:
        raise ValueError(f"listen must be host:port, got {text!r}")
    try:
        port = int(port_text)
    except ValueError as exc:
        raise ValueError(f"listen port is not a number: {text!r}") from exc
    if not (0 <= port <= 65535):
        raise ValueError(f"listen port is outside 0..65535: {text!r}")
    return host.strip("[]"), port


def credentials_from_env(env: Mapping[str, str] | None = None) -> tuple[str, str | None]:
    """The Basic-auth credentials `hng web` enforces: ``(username, password or None)``.

    ``HNG_WEB_PASSWORD`` turns authentication on (the package passes Umbrel's per-install
    ``APP_PASSWORD``); ``HNG_WEB_USERNAME`` is the username and defaults to ``admin``, the
    manifest's ``defaultUsername``. An unset or empty password returns ``None``, leaving
    a plain local ``hng web`` open as before.
    """
    source = os.environ if env is None else env
    username = str(source.get(ENV_WEB_USERNAME) or "").strip() or DEFAULT_WEB_USERNAME
    password = str(source.get(ENV_WEB_PASSWORD) or "")
    return username, (password or None)


# ── the one setting the page edits ──────────────────────────────────────────

def operator_npubs(config_path: Path) -> list[str]:
    """`groups.operator` as written in the config, or an empty list when it is absent."""
    try:
        data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    groups = data.get("groups") if isinstance(data, dict) else None
    operator = groups.get("operator") if isinstance(groups, dict) else None
    if not isinstance(operator, list):
        return []
    return [str(entry).strip() for entry in operator if str(entry or "").strip()]


def save_operator(config_path: Path, text: str) -> list[str]:
    """Set ``groups.operator`` from one npub (or 64-hex key) per line and return them.

    A key that cannot be decoded is refused rather than stored: a typo here would meet
    the example's own ``strangers`` rule silently, which is a person locked out with no
    error anywhere. The file is rewritten atomically, keeping every other key; YAML
    comments are not preserved by the round trip (the shipped config carries its comments
    in the docs, and the file is small).
    """
    entries = [part.strip() for part in str(text or "").replace(",", "\n").splitlines()]
    npubs: list[str] = []
    for entry in entries:
        if not entry:
            continue
        try:
            npubs.append(npub_encode(npub_decode(entry)))
        except CryptoError as exc:
            raise ValueError(f"{entry}: {exc}") from None
    path = Path(config_path)
    loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{path.name} is not a YAML mapping")
    groups = loaded.get("groups")
    if not isinstance(groups, dict):
        groups = {}
    groups["operator"] = npubs
    loaded["groups"] = groups
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(yaml.safe_dump(loaded, sort_keys=False), encoding="utf-8")
    os.replace(tmp, path)
    return npubs


def plugin_installed(hermes_home: Path | None) -> bool | None:
    """Whether the Hermes home this deployment shares already carries the Nostr plugin."""
    if hermes_home is None:
        return None
    plugin_dir = Path(hermes_home) / "plugins" / "nostr"
    return any((plugin_dir / marker).is_file() for marker in _PLUGIN_MARKERS)


def gateway_npub(health: dict[str, Any] | None) -> str:
    """The identity the health frame names, as an npub; empty when there is none."""
    identity = str((health or {}).get("identity") or "").strip()
    if not identity:
        return ""
    try:
        return npub_encode(identity)
    except Exception:  # noqa: BLE001 - a page is not worth raising over a bad key
        return identity


# ── rendering ───────────────────────────────────────────────────────────────

def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


_STYLE = """
:root{color-scheme:light dark;--bg:#f4f5f7;--card:#fff;--ink:#14161b;--muted:#5b6272;
--line:#dde1e9;--ok:#12692f;--okbg:#e6f4ea;--warn:#7a5200;--warnbg:#fdf3d7;
--bad:#a8231a;--badbg:#fbe6e4;--accent:#3451b2;--code:#eef0f5}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#181b22;--ink:#e8eaf0;
--muted:#9aa1b2;--line:#2a2f3a;--ok:#79d68d;--okbg:#12281a;--warn:#ecc25a;
--warnbg:#29230c;--bad:#f08a80;--badbg:#2c1512;--accent:#8fb0ff;--code:#222733}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:920px;margin:0 auto;padding:28px 18px 40px}
header h1{margin:0 0 2px;font-size:1.5rem}
header p{margin:0 0 22px;color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
padding:18px 20px;margin:0 0 16px}
.card h2{margin:0 0 8px;font-size:1.05rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px}
.grid .card{margin:0}
.verdict{border-left:6px solid var(--line)}
.verdict.ok{border-left-color:var(--ok);background:var(--okbg)}
.verdict.degraded{border-left-color:var(--warn);background:var(--warnbg)}
.verdict.down{border-left-color:var(--bad);background:var(--badbg)}
.verdict h2{margin-bottom:4px}
.verdict p{margin:4px 0}
.muted{color:var(--muted)}
.small{font-size:.86rem}
code{background:var(--code);border-radius:5px;padding:1px 5px;
font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.9em;word-break:break-all}
.npub{display:block;padding:8px 10px;font-size:.95rem}
ul.reasons{margin:8px 0 0;padding-left:20px}
textarea{width:100%;min-height:86px;border:1px solid var(--line);border-radius:8px;
background:var(--bg);color:var(--ink);padding:8px 10px;
font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.9rem}
label{display:block;margin-bottom:6px;font-weight:600}
button{margin-top:10px;border:0;border-radius:8px;background:var(--accent);color:#fff;
padding:8px 16px;font-size:.95rem;cursor:pointer}
table{width:100%;border-collapse:collapse;font-size:.9rem}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);
vertical-align:top}
th{color:var(--muted);font-weight:600}
tr:last-child td{border-bottom:0}
.badge{display:inline-block;border-radius:999px;padding:1px 9px;font-size:.8rem;
font-weight:600}
.badge.ok{background:var(--okbg);color:var(--ok)}
.badge.warn{background:var(--warnbg);color:var(--warn)}
.badge.bad{background:var(--badbg);color:var(--bad)}
.notice{border-radius:8px;padding:10px 12px;margin:0 0 12px}
.notice.ok{background:var(--okbg)}
.notice.bad{background:var(--badbg)}
footer{color:var(--muted);font-size:.85rem;margin-top:24px}
a{color:var(--accent)}
"""


def _verdict_badge(severity: str) -> str:
    cls = {"ok": "ok", "warn": "warn", "bad": "bad"}.get(str(severity), "warn")
    return f'<span class="badge {cls}">{_e(severity or "unknown")}</span>'


def _relay_rows(health: dict[str, Any]) -> str:
    rows = []
    for entry in ((health.get("relays") or {}).get("list") or []):
        if not isinstance(entry, dict):
            continue
        age = human_age(entry.get("age_s")) if entry.get("last_event_at") else "-"
        rows.append(
            "<tr>"
            f"<td><code>{_e(entry.get('relay'))}</code></td>"
            f"<td>{_verdict_badge(entry.get('severity'))} {_e(entry.get('verdict') or entry.get('state'))}</td>"
            f"<td>{_e(age)}</td>"
            f"<td>{_e(entry.get('events', 0))}</td>"
            f"<td>{_e(entry.get('detail') or '')}</td>"
            "</tr>"
        )
    if not rows:
        return '<p class="muted">No relay verdicts yet.</p>'
    return (
        "<table><thead><tr><th>Relay</th><th>State</th><th>Last event</th>"
        "<th>Events</th><th>Detail</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _plane_rows(health: dict[str, Any]) -> str:
    rows = []
    planes = health.get("planes") or {}
    for name, plane in planes.items():
        if not isinstance(plane, dict):
            continue
        last = ("no events" if plane.get("last_event_at") is None
                else f"{human_age(plane.get('age_s'))} ago")
        state = "degraded" if plane.get("degraded") else "ok"
        rows.append(
            "<tr>"
            f"<td>{_e(name)}</td>"
            f"<td>{_verdict_badge('bad' if plane.get('degraded') else 'ok')} {_e(state)}</td>"
            f"<td>{_e(last)}</td>"
            f"<td>{_e(plane.get('events', 0))}</td>"
            f"<td>{_e(plane.get('pending', 0))}</td>"
            f"<td>{_e(plane.get('blocked', 0))}</td>"
            "</tr>"
        )
    if not rows:
        return '<p class="muted">No plane counters yet.</p>'
    return (
        "<table><thead><tr><th>Plane</th><th>State</th><th>Last event</th>"
        "<th>Messages</th><th>Pending</th><th>Blocked</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _hermes_section(installed: bool | None) -> str:
    if installed is True:
        return (
            "<p><strong>Nostr plugin: installed.</strong> Hermes Agent carries the plugin "
            "and connects to this gateway on the path it expects by default, so no "
            "address needs typing.</p>"
            "<p class=\"muted small\">Open Hermes Agent to chat with your agent. To have "
            "reminders and scheduled reports sent to you, set your own npub as the "
            "plugin's home channel in Hermes.</p>"
        )
    if installed is False:
        return (
            "<p><strong>Nostr plugin: not installed yet.</strong> Open Hermes Agent, go "
            "to <em>Hermes Market → Plugins</em>, and install <em>Nostr</em> from the "
            "catalog (on a shell: <code>hermes plugins install nostr</code>).</p>"
            "<p class=\"muted small\">The plugin looks for this gateway at its default "
            "socket path, which is where this app puts it — there is no address to "
            "type.</p>"
        )
    return (
        "<p>Hermes Agent delivers Nostr messages to your agent through its <em>Nostr</em> "
        "plugin. Install it from <em>Hermes Market → Plugins</em> (catalog entry "
        "<em>Nostr</em>) or with <code>hermes plugins install nostr</code>.</p>"
        "<p class=\"muted small\">The plugin looks for this gateway at its default "
        "socket path, which is where this app puts it.</p>"
    )


def render_page(health: dict[str, Any] | None, *, operator: Sequence[str], csrf: str,
                plugin: bool | None = None, saved: bool = False, error: str = "",
                config_path: str = "") -> str:
    """The one page: status, identity, setup and traffic, every value escaped."""
    health = health if isinstance(health, dict) else {}
    verdict = str(health.get("verdict") or "down")
    if verdict not in ("ok", "degraded", "down"):
        verdict = "degraded" if health.get("daemon") else "down"
    title = {
        "ok": "Gateway is running",
        "degraded": "Gateway needs attention",
        "down": "Gateway is not answering",
    }[verdict]
    npub = gateway_npub(health)
    reasons = [str(reason) for reason in (health.get("reasons") or []) if str(reason)]
    reasons_html = (
        '<ul class="reasons">' + "".join(f"<li>{_e(reason)}</li>" for reason in reasons)
        + "</ul>"
        if reasons else ""
    )
    summary = str(health.get("summary") or "")
    socket_path = str(health.get("socket") or "")

    notices = []
    if saved:
        notices.append(
            '<div class="notice ok"><strong>Saved.</strong> Restart the Hermes Nostr '
            "Gateway app from the Umbrel dashboard to apply the new list — the gateway "
            "reads its rules at startup.</div>"
        )
    if error:
        notices.append(f'<div class="notice bad"><strong>Not saved.</strong> {_e(error)}</div>')

    identity_html = (
        f'<code class="npub">{_e(npub)}</code>' if npub
        else '<p class="muted">The gateway has no identity yet. The app generates one on '
             "first start; if this page stays blank, check the app's logs.</p>"
    )
    operator_value = "\n".join(str(item) for item in operator)

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hermes Nostr Gateway</title>
<style>{_STYLE}</style>
</head>
<body>
<main>
<header>
  <h1>Hermes Nostr Gateway</h1>
  <p>Nostr DMs, mentions and channels for Hermes Agent</p>
</header>

<section class="card verdict {_e(verdict)}" aria-live="polite">
  <h2>{_e(title)}</h2>
  {f'<p>{_e(summary)}</p>' if summary else ''}
  {reasons_html}
  {f'<p class="muted small">Daemon: {_e(health.get("daemon_error") or "not reachable")}</p>' if verdict == "down" and health.get("daemon_error") else ''}
</section>

{"".join(notices)}

<div class="grid">
  <section class="card">
    <h2>This gateway's Nostr address</h2>
    {identity_html}
    <p class="muted small">Share this npub with the people who should be able to reach
    your agent on Nostr. It is the gateway's own key — nobody else holds it.</p>
  </section>

  <section class="card">
    <h2>Hermes Agent</h2>
    {_hermes_section(plugin)}
  </section>
</div>

<section class="card">
  <h2>Who can message your agent</h2>
  <form method="post" action="/setup" autocomplete="off">
    <input type="hidden" name="csrf" value="{_e(csrf)}">
    <label for="operator">Your Nostr addresses (one npub per line)</label>
    <textarea id="operator" name="operator" rows="3"
      placeholder="npub1...">{_e(operator_value)}</textarea>
    <button type="submit">Save</button>
  </form>
  <p class="muted small" style="margin-top:12px">Only the keys listed here may send DMs
  and mentions to your agent; everyone else is refused. These are saved as
  <code>groups.operator</code> in the app's <code>config.yaml</code>. Restart the app
  after saving to apply them.</p>
</section>

<section class="card">
  <h2>Relays</h2>
  {_relay_rows(health)}
</section>

<section class="card">
  <h2>Traffic</h2>
  {_plane_rows(health)}
</section>

<footer>
  {f'Config: <code>{_e(config_path)}</code> &middot; ' if config_path else ''}
  {f'Socket: <code>{_e(socket_path)}</code> &middot; ' if socket_path else ''}
  <a href="/">Refresh</a>
</footer>
</main>
</body>
</html>
"""


# ── the HTTP server ─────────────────────────────────────────────────────────

HealthProvider = Callable[[], Awaitable[dict[str, Any]]]


class StatusServer:
    """The status and setup page over one loopback or container port.

    `health` is async and returns the same frame `hng health --json` prints; it is
    awaited per request so the page always shows the daemon's answer now rather than a
    cached one. The only state this server writes is `groups.operator` in
    `config_path`, through `save_operator`.
    """

    def __init__(self, health: HealthProvider, *, config_path: Path,
                 hermes_home: Path | None = None,
                 host: str = "127.0.0.1", port: int = 8099,
                 username: str = DEFAULT_WEB_USERNAME, password: str | None = None):
        self.health = health
        self.config_path = Path(config_path)
        self.hermes_home = Path(hermes_home) if hermes_home else None
        self.host = str(host or "127.0.0.1")
        self.port = int(port)
        self.username = str(username or DEFAULT_WEB_USERNAME)
        self.password = str(password) if password else None
        self.csrf = secrets.token_urlsafe(24)
        self._server: asyncio.AbstractServer | None = None
        self._bound_port: int | None = None

    @property
    def address(self) -> tuple[str, int]:
        return self.host, int(self._bound_port if self._bound_port is not None else self.port)

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        sockets = self._server.sockets or []
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])
        log.info("status page listening on %s:%d", self.host, self.address[1])

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        try:
            await asyncio.wait_for(server.wait_closed(), timeout=2)
        except (asyncio.TimeoutError, TimeoutError):
            log.warning("status page still had open connections at shutdown")

    async def _snapshot(self) -> tuple[dict[str, Any] | None, str]:
        try:
            frame = await self.health()
            if isinstance(frame, dict):
                return frame, ""
            return None, "the health provider returned no frame"
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - a broken read is a page
            # SystemExit too: `build()` and `load_config()` exit rather than raise when
            # the identity or the config is missing, and that must be the page's down
            # card, not the connection dropped.
            log.warning("status page cannot read the gateway's health: %s", exc)
            return None, str(exc) or exc.__class__.__name__

    def _page(self, health: dict[str, Any] | None, *, saved: bool = False,
              error: str = "") -> bytes:
        return render_page(
            health,
            operator=operator_npubs(self.config_path),
            csrf=self.csrf,
            plugin=plugin_installed(self.hermes_home),
            saved=saved,
            error=error,
            config_path=str(self.config_path),
        ).encode("utf-8")

    def _authorized(self, header: str) -> bool:
        """Whether a request may proceed: open when no password is set, else Basic auth.

        Both halves are compared in constant time and both comparisons always run, so a
        wrong username and a wrong password take the same time and a caller cannot learn
        which one matched.
        """
        if self.password is None:
            return True
        scheme, _sep, payload = str(header or "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            decoded = base64.b64decode(payload.strip(), validate=True).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return False
        user, sep, given = decoded.partition(":")
        if not sep:
            return False
        user_ok = secrets.compare_digest(user.encode("utf-8"),
                                         self.username.encode("utf-8"))
        password_ok = secrets.compare_digest(given.encode("utf-8"),
                                             self.password.encode("utf-8"))
        return user_ok and password_ok

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        head_only = False
        try:
            line = await asyncio.wait_for(reader.readline(), _READ_TIMEOUT_S)
            if not line or len(line) > _MAX_HEAD:
                return await self._respond(writer, 400)
            parts = line.decode("latin-1").rstrip("\r\n").split(" ")
            if len(parts) != 3:
                return await self._respond(writer, 400)
            method, target, version = parts
            head_only = method == "HEAD"
            total = len(line)
            content_length = ""
            authorization = ""
            while True:
                header = await asyncio.wait_for(reader.readline(), _READ_TIMEOUT_S)
                total += len(header)
                if total > _MAX_HEAD:
                    return await self._respond(writer, 400, head_only=head_only)
                if header in (b"\r\n", b"\n", b""):
                    break
                name, _sep, value = header.decode("latin-1").partition(":")
                key = name.strip().lower()
                if key == "content-length":
                    content_length = value.strip()
                elif key == "authorization":
                    authorization = value.strip()
            if not version.startswith("HTTP/"):
                return await self._respond(writer, 400, head_only=head_only)
            # Before any route: a caller without the credentials learns nothing — not the
            # page, not the health frame, not the CSRF token.
            if not self._authorized(authorization):
                return await self._respond(writer, 401, b"Authentication required\n",
                                           head_only=head_only,
                                           headers={"WWW-Authenticate": _BASIC_CHALLENGE})
            try:
                split = urlsplit(target)
                path = unquote(split.path or "/")
            except ValueError:
                return await self._respond(writer, 400, head_only=head_only)

            if method in ("GET", "HEAD"):
                if path == "/":
                    frame, problem = await self._snapshot()
                    if problem:
                        frame = {"verdict": "down", "daemon": False, "daemon_error": problem}
                    saved = "saved=1" in (split.query or "")
                    body = self._page(frame, saved=saved)
                    status = 503 if problem else 200
                    return await self._respond(writer, status, body,
                                               "text/html; charset=utf-8",
                                               head_only=head_only)
                if path == "/health.json":
                    frame, problem = await self._snapshot()
                    if problem:
                        body = json.dumps({"verdict": "down", "error": problem}).encode()
                        return await self._respond(writer, 503, body, "application/json",
                                                   head_only=head_only)
                    return await self._respond(writer, 200, json.dumps(frame).encode(),
                                               "application/json", head_only=head_only)
                if path == "/favicon.ico":
                    return await self._respond(writer, 204, head_only=head_only)
                return await self._respond(writer, 404, head_only=head_only)

            if method == "POST" and path == "/setup":
                if not content_length.isdigit() or int(content_length) > _MAX_BODY:
                    return await self._respond(writer, 400)
                raw = await asyncio.wait_for(reader.readexactly(int(content_length)),
                                             _READ_TIMEOUT_S)
                form = parse_qs(raw.decode("utf-8", "replace"))
                token = (form.get("csrf") or [""])[0]
                if not secrets.compare_digest(str(token), self.csrf):
                    return await self._respond(writer, 403)
                try:
                    save_operator(self.config_path, (form.get("operator") or [""])[0])
                except ValueError as exc:
                    frame, _problem = await self._snapshot()
                    page = self._page(frame, error=str(exc))
                    return await self._respond(writer, 400, page, "text/html; charset=utf-8")
                return await self._respond(writer, 303,
                                           headers={"Location": "/?saved=1"})

            if method not in ("GET", "HEAD", "POST"):
                return await self._respond(writer, 405, head_only=head_only,
                                           headers={"Allow": "GET, HEAD, POST"})
            return await self._respond(writer, 404, head_only=head_only)
        except (asyncio.TimeoutError, TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError, ConnectionError, ValueError,
                UnicodeDecodeError):
            try:
                await self._respond(writer, 400)
            except (ConnectionError, OSError):
                pass
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - one request must not kill it
            log.exception("status page request failed: %s", exc)
            try:
                await self._respond(writer, 500)
            except (ConnectionError, OSError):
                pass

    async def _respond(self, writer: asyncio.StreamWriter, status: int, body: bytes = b"",
                       content_type: str = "text/plain; charset=utf-8", *,
                       headers: dict[str, str] | None = None,
                       head_only: bool = False) -> None:
        reason = _REASONS.get(status, "Error")
        lines = [f"HTTP/1.1 {status} {reason}"]
        if status != 204:
            lines += [f"Content-Type: {content_type}", f"Content-Length: {len(body)}"]
        lines += ["Connection: close", "Cache-Control: no-store",
                  "X-Content-Type-Options: nosniff"]
        for key, value in (headers or {}).items():
            lines.append(f"{key}: {value}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        if body and not head_only and status != 204:
            writer.write(body)
        await writer.drain()
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass
