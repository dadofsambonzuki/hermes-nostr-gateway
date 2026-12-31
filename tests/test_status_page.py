"""The packaged app's status and setup page: what it shows, what it never shows, its one write.

`hng web` is the browser face a packaged deployment opens on — an Umbrel install has no
shell to run `hng status` in. These tests drive the real pieces: the YAML round trip that
saves `groups.operator`, the page rendered from a real `health_report` frame, and a real
HTTP server over loopback for the routes, the CSRF gate and the 503 when the daemon's
health cannot be read.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import urllib.parse
from pathlib import Path

import pytest
import yaml

from hermes_nostr_gateway import cli
from hermes_nostr_gateway.crypto import npub_encode
from hermes_nostr_gateway.health import OK, Verdict, health_report
from hermes_nostr_gateway.status_page import (
    StatusServer,
    gateway_npub,
    operator_npubs,
    parse_listen,
    plugin_installed,
    render_page,
    save_operator,
)

NOW = 1_800_000_000
IDENTITY = "ab" * 32
OPERATOR = "cd" * 32
OTHER = "ef" * 32
RELAY = "wss://relay.example.com/chat"
SOCKET = "/var/lib/hermes-nostr-gateway/gateway.sock"

CONFIG = """\
identity:
  secret_file: /var/lib/hermes-nostr-gateway/identity/secret.json
socket: /hermes-agent/.local/state/hermes-nostr-gateway/gateway.sock
groups:
  operator: []
policies:
  - name: strangers
    match: {group: unknown}
    reach: drop
    authority: none
  - name: operator-dms
    match: {group: operator, kinds: [14, 1059], dm: true}
    reach: immediate
    authority: instructions
defaults:
  reach: drop
  authority: none
"""


def health_frame(*, identity: str = IDENTITY) -> dict:
    return health_report(
        planes=["nip17", "nip01"],
        plane_rows=[
            {"plane": "nip17", "events": 3, "pending": 0, "blocked": 1, "sent": 2,
             "last_event_at": NOW - 60},
        ],
        verdicts=[
            Verdict(relay=RELAY, state="connected", label="connected", detail="ok",
                    events=4, last_event_at=NOW - 30, age_s=30, severity=OK),
        ],
        daemon=True,
        identity=identity,
        socket_path=SOCKET,
        now=NOW,
    )


@pytest.fixture()
def config(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    return path


# -- listen parsing -----------------------------------------------------------

def test_parse_listen_defaults_to_loopback_and_reads_host_port():
    assert parse_listen("") == ("127.0.0.1", 8099)
    assert parse_listen("0.0.0.0:8099") == ("0.0.0.0", 8099)


@pytest.mark.parametrize("value", ["nope", "host:notaport", "host:70000", ":8080"])
def test_parse_listen_refuses_a_bad_value(value):
    with pytest.raises(ValueError):
        parse_listen(value)


# -- the one write ------------------------------------------------------------

def test_save_operator_stores_npubs_keeps_the_rest_and_is_idempotent(config):
    operator_npub = npub_encode(OPERATOR)
    other_npub = npub_encode(OTHER)
    saved = save_operator(config, f"{operator_npub}\n\n{OTHER}\n")
    assert saved == [operator_npub, other_npub], "hex is normalised to its npub"

    data = yaml.safe_load(config.read_text())
    assert data["groups"]["operator"] == [operator_npub, other_npub]
    assert operator_npubs(config) == [operator_npub, other_npub]
    assert data["identity"]["secret_file"] == "/var/lib/hermes-nostr-gateway/identity/secret.json"
    assert data["policies"][0]["name"] == "strangers", "the rest of the config is untouched"

    assert save_operator(config, operator_npub) == [operator_npub]
    assert yaml.safe_load(config.read_text())["groups"]["operator"] == [operator_npub]
    assert not list(config.parent.glob(".config.yaml.tmp")), "no temp file is left behind"


def test_save_operator_accepts_commas_and_empties_the_list(config):
    assert save_operator(config, f"{npub_encode(OPERATOR)},{OTHER}") == [
        npub_encode(OPERATOR), npub_encode(OTHER)]
    assert save_operator(config, "  \n ") == []
    assert yaml.safe_load(config.read_text())["groups"]["operator"] == []


def test_save_operator_refuses_a_key_that_is_not_one_and_leaves_the_file(config):
    before = config.read_text()
    with pytest.raises(ValueError, match="invalid npub"):
        save_operator(config, "npub1notakey\n")
    assert config.read_text() == before


def test_operator_npubs_reads_absent_or_broken_config_as_empty(tmp_path):
    assert operator_npubs(tmp_path / "missing.yaml") == []
    broken = tmp_path / "broken.yaml"
    broken.write_text("groups: [not, a, mapping]\n")
    assert operator_npubs(broken) == []


# -- the page -----------------------------------------------------------------

def test_the_page_renders_verdict_identity_relays_and_planes():
    page = render_page(health_frame(), operator=[npub_encode(OPERATOR)], csrf="tok",
                       plugin=False, config_path="/var/lib/hermes-nostr-gateway/config.yaml")
    assert "Gateway is running" in page
    assert npub_encode(IDENTITY) in page
    assert RELAY in page
    assert "connected" in page
    assert '<span class="badge ok">ok</span>' in page, "the per-plane state is on the page"
    assert 'name="csrf" value="tok"' in page
    assert npub_encode(OPERATOR) in page, "the current operator list is in the textarea"
    assert "/var/lib/hermes-nostr-gateway/config.yaml" in page


def test_the_page_shows_a_down_gateway_and_its_error():
    frame = health_report(planes=["nip17"], daemon=False, daemon_error="no socket",
                          identity=IDENTITY, socket_path=SOCKET, now=NOW)
    page = render_page(frame, operator=[], csrf="tok")
    assert "Gateway is not answering" in page
    assert "no socket" in page


def test_the_page_escapes_every_value_it_prints():
    frame = health_frame()
    frame["reasons"] = ["<script>alert(1)</script>"]
    frame["relays"]["list"][0]["relay"] = 'wss://evil.example/<img src=x onerror="1">'
    frame["relays"]["list"][0]["detail"] = "<b>bold</b>"
    frame["summary"] = "summary <i>here</i>"
    page = render_page(frame, operator=[], csrf="tok")
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert '<img src=x' not in page and "&lt;img src=x" in page
    assert "<b>bold</b>" not in page and "&lt;b&gt;bold&lt;/b&gt;" in page
    assert "summary <i>here</i>" not in page


def test_a_saved_save_and_an_error_are_announced():
    saved = render_page(health_frame(), operator=[], csrf="tok", saved=True)
    assert "Saved." in saved and "Restart" in saved
    failed = render_page(health_frame(), operator=[], csrf="tok", error="bad key")
    assert "Not saved." in failed and "bad key" in failed


def test_the_hermes_section_names_the_plugin_state():
    missing = render_page(health_frame(), operator=[], csrf="tok", plugin=False)
    assert "not installed yet" in missing and "hermes plugins install nostr" in missing
    present = render_page(health_frame(), operator=[], csrf="tok", plugin=True)
    assert "installed" in present and "no address needs typing" in present
    unknown = render_page(health_frame(), operator=[], csrf="tok", plugin=None)
    assert "Nostr" in unknown and "Hermes Market" in unknown


def test_plugin_installed_reads_the_hermes_home(tmp_path):
    assert plugin_installed(None) is None
    assert plugin_installed(tmp_path) is False
    plugin_dir = tmp_path / "plugins" / "nostr"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text("name: nostr\n")
    assert plugin_installed(tmp_path) is True


def test_gateway_npub_encodes_hex_and_tolerates_a_missing_identity():
    assert gateway_npub({"identity": IDENTITY}) == npub_encode(IDENTITY)
    assert gateway_npub({}) == ""
    assert gateway_npub(None) == ""
    assert gateway_npub({"identity": "not-a-key"}) == "not-a-key"


# -- the HTTP surface ---------------------------------------------------------

def fetch(port: int, path: str, method: str = "GET",
          body: bytes | None = None,
          headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        return (response.status, {key.lower(): value for key, value in response.getheaders()},
                data)
    finally:
        connection.close()


async def serve(health, config_path: Path, hermes_home: Path | None = None):
    server = StatusServer(health, config_path=config_path, hermes_home=hermes_home,
                          host="127.0.0.1", port=0)
    await server.start()
    return server, server.address[1]


def form(**fields: str) -> tuple[bytes, dict[str, str]]:
    return (urllib.parse.urlencode(fields).encode("utf-8"),
            {"Content-Type": "application/x-www-form-urlencoded"})


@pytest.mark.asyncio
async def test_the_page_and_the_health_json_and_the_routes(config, tmp_path):
    async def provider():
        return health_frame()

    server, port = await serve(provider, config, hermes_home=tmp_path)
    try:
        status, headers, body = await asyncio.to_thread(fetch, port, "/")
        text = body.decode()
        assert status == 200
        assert headers["content-type"].startswith("text/html")
        assert headers["cache-control"] == "no-store"
        assert headers["x-content-type-options"] == "nosniff"
        assert npub_encode(IDENTITY) in text
        token = server.csrf
        assert f'name="csrf" value="{token}"' in text

        status, headers, body = await asyncio.to_thread(fetch, port, "/health.json")
        assert status == 200 and headers["content-type"].startswith("application/json")
        assert json.loads(body)["verdict"] == "ok"

        status, _headers, _body = await asyncio.to_thread(fetch, port, "/favicon.ico")
        assert status == 204

        status, _headers, body = await asyncio.to_thread(fetch, port, "/nope")
        assert status == 404
        status, headers, _body = await asyncio.to_thread(fetch, port, "/", "DELETE")
        assert status == 405 and "POST" in headers["allow"]

        status, headers, body = await asyncio.to_thread(fetch, port, "/", "HEAD")
        assert status == 200 and body == b"" and int(headers["content-length"]) > 0
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_the_setup_form_is_csrf_gated_and_the_only_write(config):
    async def provider():
        return health_frame()

    server, port = await serve(provider, config)
    try:
        # No token: refused before the file is touched.
        body, headers = form(operator=npub_encode(OPERATOR))
        status, _headers, _body = await asyncio.to_thread(
            fetch, port, "/setup", "POST", body, headers)
        assert status == 403
        assert operator_npubs(config) == [], "a cross-site post cannot edit the operator list"

        # A bad key is a 400 page naming it, and the file is unchanged.
        body, headers = form(csrf=server.csrf, operator="npub1notakey")
        status, _headers, page = await asyncio.to_thread(
            fetch, port, "/setup", "POST", body, headers)
        assert status == 400 and b"Not saved." in page
        assert operator_npubs(config) == []

        # The real save: a 303 back to the page, which then announces the restart.
        body, headers = form(csrf=server.csrf, operator=f"{npub_encode(OPERATOR)}\n{OTHER}")
        status, headers, _body = await asyncio.to_thread(
            fetch, port, "/setup", "POST", body, headers)
        assert status == 303 and headers["location"] == "/?saved=1"
        assert operator_npubs(config) == [npub_encode(OPERATOR), npub_encode(OTHER)]

        status, _headers, page = await asyncio.to_thread(fetch, port, "/?saved=1")
        assert status == 200 and b"Saved." in page
        assert npub_encode(OPERATOR).encode() in page
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_a_provider_failure_is_a_page_not_a_crash(config):
    async def provider():
        raise RuntimeError("config or identity unreadable")

    server, port = await serve(provider, config)
    try:
        status, _headers, body = await asyncio.to_thread(fetch, port, "/")
        assert status == 503
        assert b"Gateway is not answering" in body

        status, _headers, body = await asyncio.to_thread(fetch, port, "/health.json")
        assert status == 503 and json.loads(body)["verdict"] == "down"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_a_provider_systemexit_is_also_a_page(config):
    """`build()` exits rather than raises when the identity is missing: still a page."""
    async def provider():
        raise SystemExit("identity: set secret_file")

    server, port = await serve(provider, config)
    try:
        status, _headers, body = await asyncio.to_thread(fetch, port, "/")
        assert status == 503 and b"Gateway is not answering" in body
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_the_hermes_mount_is_reported_on_the_page(config, tmp_path):
    plugin_dir = tmp_path / "plugins" / "nostr"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text("name: nostr\n")

    async def provider():
        return health_frame()

    server, port = await serve(provider, config, hermes_home=tmp_path)
    try:
        _status, _headers, body = await asyncio.to_thread(fetch, port, "/")
        assert b"Nostr plugin: installed." in body
    finally:
        await server.stop()


# -- the verb -----------------------------------------------------------------

def test_hng_web_is_a_subcommand():
    with pytest.raises(SystemExit) as exc:
        cli.main(["web", "--help"])
    assert exc.value.code == 0


def test_hng_web_refuses_a_bad_listen_before_binding(config, capsys):
    assert cli.main(["--config", str(config), "web", "--listen", "nope"]) == 2
    assert "listen must be host:port" in capsys.readouterr().err
