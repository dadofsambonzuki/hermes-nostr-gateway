"""The Umbrel app package under `umbrel/hermes-nostr-gateway/`: its shape and its contract.

The package cannot be exercised by pytest end to end (it needs an Umbrel and a registry),
so what is checked here is everything the package's correctness rests on: the manifest
fields the App Store lint requires, the compose wiring that puts the page behind app_proxy
and hands the daemon Hermes Agent's data folder, the shipped config (paths that agree with
the Dockerfile's volume and with the Hermes plugin's default socket path, a policy that
refuses strangers and admits the operator), and the pre-start hook that generates the
identity once and creates the socket directory.

The place where the package and the Hermes side meet is pinned: the adapter's default
socket path in `integrations/hermes-plugin/adapter.py` must equal the socket path the
shipped config names, under `/hermes-agent` (the mount of Hermes's data folder, whose home
inside the container is `/opt/data`). Move either side and this test fails, instead of the
two silently disagreeing on an Umbrel.
"""

from __future__ import annotations

import json
import re
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from hermes_nostr_gateway.cli import normalise_groups
from hermes_nostr_gateway.crypto import npub_encode, parse_secret, pubkey_from_secret
from hermes_nostr_gateway.policy import Policy
from hermes_nostr_gateway.server import socket_path_problem
from hermes_nostr_gateway.status_page import DEFAULT_WEB_USERNAME

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "umbrel" / "hermes-nostr-gateway"
MANIFEST = PACKAGE / "umbrel-app.yml"
COMPOSE = PACKAGE / "docker-compose.yml"
CONFIG = PACKAGE / "data" / "gateway" / "config.yaml"
HOOK = PACKAGE / "hooks" / "pre-start"
PATCH = ROOT / "umbrel" / "hermes-agent-data-dir.patch"
ADAPTER = ROOT / "integrations" / "hermes-plugin" / "adapter.py"

APP_ID = "hermes-nostr-gateway"
VOLUME = "/var/lib/hermes-nostr-gateway"
HERMES_MOUNT = "/hermes-agent"
#: The Hermes Agent container's home (/opt/data), which is what its data folder is at.
HERMES_HOME_IN_CONTAINER = "/opt/data"

STRANGER = "ab" * 32
OPERATOR = "cd" * 32


@pytest.fixture(scope="module")
def manifest() -> dict:
    return yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def config() -> dict:
    return yaml.safe_load(CONFIG.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def services(compose) -> dict:
    return compose["services"]


@pytest.fixture(scope="module")
def version() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


# -- manifest -----------------------------------------------------------------

REQUIRED_MANIFEST_FIELDS = (
    "manifestVersion", "id", "category", "name", "version", "tagline", "description",
    "developer", "website", "dependencies", "repo", "support", "port", "gallery", "path",
    "submitter", "submission",
)


def test_the_manifest_has_every_field_the_app_store_lint_requires(manifest):
    for field in REQUIRED_MANIFEST_FIELDS:
        assert field in manifest, f"manifest is missing {field}"
    assert manifest["id"] == APP_ID
    assert manifest["manifestVersion"] == 1
    assert manifest["category"] == "ai"
    assert manifest["storage"] == {"dataRoot": "data"}
    assert manifest["tagline"].strip() and manifest["description"].strip()
    assert manifest["developer"].strip() and manifest["submitter"].strip()
    for field in ("website", "repo", "support"):
        assert str(manifest[field]).startswith("https://"), field
    assert manifest["path"] == ""
    assert manifest["gallery"] == []
    assert manifest["releaseNotes"] == "", "new App Store packages leave releaseNotes empty"
    assert "icon" not in manifest, "the official store hosts the icon itself"
    assert isinstance(manifest["port"], int) and 0 < manifest["port"] < 65536


def test_the_manifest_depends_on_the_hermes_agent_app(manifest):
    assert manifest["dependencies"] == ["hermes-agent"]


def test_the_manifest_version_is_the_project_version(manifest, version):
    assert manifest["version"] == version


def test_the_manifest_shows_the_owner_the_pages_own_login(manifest):
    """The page requires HTTP Basic auth (admin / APP_PASSWORD); deterministicPassword
    makes Umbrel display that per-install password in the app's details."""
    assert manifest["defaultUsername"] == DEFAULT_WEB_USERNAME
    assert manifest["deterministicPassword"] is True
    assert not manifest.get("defaultPassword"), (
        "the password is the per-install APP_PASSWORD, never a literal in the manifest")


def test_submission_is_empty_until_the_pull_request_exists(manifest):
    """It is filled at submission; the package README says when and with what."""
    submission = manifest["submission"]
    assert submission == "" or re.fullmatch(
        r"https://github\.com/getumbrel/umbrel-apps/pull/\d+", submission), submission


# -- compose ------------------------------------------------------------------

def test_the_page_is_what_the_app_proxy_opens(services):
    proxy = services["app_proxy"]["environment"]
    assert proxy["APP_HOST"] == f"{APP_ID}_web_1"
    assert proxy["APP_PORT"] == 8099
    assert "web" in services, "APP_HOST names the web service"


def test_both_services_run_the_same_published_image(services, version):
    images = {name: services[name]["image"] for name in ("gateway", "web")}
    assert set(images.values()) == {f"ghcr.io/dadofsambonzuki/{APP_ID}:{version}"}
    for name in ("gateway", "web"):
        assert "build" not in services[name]
        assert "ports" not in services[name], "app_proxy is the only way in"
        assert "network_mode" not in services[name]
        assert services[name].get("user") == "1000:1000"
        assert services[name].get("restart") == "on-failure"


def test_the_gateway_runs_the_daemons_default_command(services):
    gateway = services["gateway"]
    assert gateway.get("command", ["serve"]) == ["serve"]
    assert gateway["environment"]["HNG_CONFIG"] == f"{VOLUME}/config.yaml"
    assert gateway.get("stop_grace_period")


def test_the_web_service_is_the_status_page_behind_the_proxy(services):
    web = services["web"]
    assert web["command"] == ["web", "--listen", "0.0.0.0:8099"]
    assert web["environment"]["HNG_CONFIG"] == f"{VOLUME}/config.yaml"
    assert web["environment"]["HNG_HERMES_HOME"] == HERMES_MOUNT


def test_the_web_service_authenticates_itself_with_the_app_password(services, manifest):
    """The page's Basic auth is the guard on Umbrel's shared network: app_proxy's login
    only covers browser traffic through the host gateway, not container-to-container."""
    web = services["web"]
    assert web["environment"]["HNG_WEB_USERNAME"] == manifest["defaultUsername"]
    assert web["environment"]["HNG_WEB_PASSWORD"] == "${APP_PASSWORD}", (
        "the page enforces the per-install APP_PASSWORD itself")
    assert "HNG_WEB_PASSWORD" not in services["gateway"]["environment"], (
        "only the browser face serves HTTP; the daemon keeps its socket-only posture")


def test_state_is_a_volume_and_the_hermes_folder_is_the_dependency_export(services):
    expected_state = "${APP_DATA_DIR}/data/gateway:" + VOLUME
    expected_hermes = "${APP_HERMES_AGENT_DATA_DIR}:" + HERMES_MOUNT
    for name in ("gateway", "web"):
        volumes = services[name]["volumes"]
        assert expected_state in volumes, name
        assert any(v == expected_hermes or v == expected_hermes + ":ro" for v in volumes), name
    assert expected_hermes in services["gateway"]["volumes"], (
        "the daemon writes its socket into Hermes's folder, so it needs write access")
    assert expected_hermes + ":ro" in services["web"]["volumes"], (
        "the page only reads Hermes's folder to report the plugin")


def test_the_compose_does_not_ask_for_host_privileges(services):
    for name, service in services.items():
        if name == "app_proxy":
            continue
        assert service.get("privileged") is not True
        assert "devices" not in service
        assert "cap_add" not in service
        for volume in service.get("volumes", []):
            assert "docker.sock" not in volume
            assert "${UMBREL_ROOT}" not in volume
            assert volume.startswith(("${APP_DATA_DIR}/", "${APP_HERMES_AGENT_DATA_DIR}:"))


# -- the contract with the Hermes Agent app ------------------------------------

def adapter_default_socket() -> str:
    """The `DEFAULT_SOCKET` constant of the Hermes plugin, read from its source."""
    source = ADAPTER.read_text(encoding="utf-8")
    match = re.search(r'^DEFAULT_SOCKET = "([^"]+)"$', source, re.MULTILINE)
    assert match, "adapter.py no longer defines DEFAULT_SOCKET"
    return match.group(1)


def test_the_socket_is_where_the_hermes_plugin_looks_by_default(config):
    default = adapter_default_socket()
    assert default.startswith("~/"), "the adapter's default is home-relative"
    # The Hermes container's HOME is /opt/data (upstream useradd -d /opt/data; s6 exports
    # HOME=/opt/data), and /opt/data is the folder the package mounts at /hermes-agent.
    expected = HERMES_MOUNT + "/" + default[len("~/"):]
    assert config["socket"] == expected
    assert socket_path_problem(config["socket"]) is None, "an AF_UNIX name has a 108-byte limit"


def test_the_hermes_agents_data_folder_comes_from_its_export():
    """The package consumes a dependency export the submission PR adds to hermes-agent."""
    patch = PATCH.read_text(encoding="utf-8")
    assert "hermes-agent/exports.sh" in patch
    assert 'export APP_HERMES_AGENT_DATA_DIR="${EXPORTS_APP_DATA_DIR}/hermes"' in patch
    compose_text = COMPOSE.read_text(encoding="utf-8")
    assert "${APP_HERMES_AGENT_DATA_DIR}" in compose_text


# -- the shipped config ---------------------------------------------------------

def test_every_persistent_path_lives_on_the_one_volume(config):
    assert config["identity"]["secret_file"].startswith(VOLUME + "/")
    assert config["store"].startswith(VOLUME + "/")
    assert config["media"]["dir"].startswith(VOLUME + "/")
    assert config["groups"]["operator"] == [], "the page fills this in; a fresh install names nobody"


def test_the_shipped_config_uses_only_keys_the_example_documents(config):
    """No invented keys: every block it sets is one config.example.yaml names.

    `socket` is documented in the example's comments rather than as a value, so it is the
    one block the parsed example does not carry.
    """
    from hermes_nostr_gateway import cli

    example = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert set(config) <= set(example) | {"socket"}, (
        f"unknown blocks: {sorted(set(config) - set(example) - {'socket'})}")
    assert cli.load_config(str(CONFIG)) == config


def daemon_policy(config: dict) -> Policy:
    """The construction the daemon uses, with the operator list replaced by a test key."""
    data = {key: config.get(key) for key in ("groups", "policies", "defaults", "rate_limit", "bots")}
    data["groups"] = {**data["groups"], "operator": [npub_encode(OPERATOR)]}
    return Policy({"groups": normalise_groups(data), "policies": data["policies"],
                   "defaults": data["defaults"], "rate_limit": data["rate_limit"],
                   "bots": data["bots"]})


@pytest.mark.parametrize(
    ("kind", "kwargs"),
    [(14, {"dm": True}), (1059, {"dm": True}), (1, {"mention": True}), (4, {"dm": True}),
     (1, {}), (7, {}), (9, {})],
    ids=["kind14-dm", "kind1059-dm", "kind1-mention", "kind4-dm", "kind1-plain", "kind7", "kind9"],
)
def test_a_stranger_is_refused_on_every_plane(config, kind, kwargs):
    decision = daemon_policy(config).decide(sender=STRANGER, kind=kind, **kwargs)
    assert decision.reach == "drop" and decision.deliverable is False
    assert decision.authority == "none"


@pytest.mark.parametrize(
    ("kind", "kwargs"),
    [(14, {"dm": True}), (1059, {"dm": True}), (1, {"mention": True}), (1111, {"mention": True}),
     (7, {})],
    ids=["dm14", "dm1059", "mention1", "comment1111", "reaction7"],
)
def test_the_operator_reaches_the_agent(config, kind, kwargs):
    decision = daemon_policy(config).decide(sender=OPERATOR, kind=kind, **kwargs)
    assert decision.reach == "immediate"
    assert decision.authority == "instructions"


# -- the pre-start hook ----------------------------------------------------------

def test_the_hook_is_executable_and_valid_bash():
    assert HOOK.is_file()
    assert HOOK.stat().st_mode & stat.S_IXUSR, "Umbrel only runs executable hooks"
    assert subprocess.run(["bash", "-n", str(HOOK)], capture_output=True).returncode == 0


def test_the_hook_generates_a_valid_identity_once_and_makes_the_socket_dir(tmp_path):
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "APP_DATA_ROOT": str(tmp_path / "data"),
        "APP_HERMES_AGENT_DATA_DIR": str(tmp_path / "hermes"),
    }
    subprocess.run(["bash", str(HOOK)], env=env, check=True)
    secret_file = tmp_path / "data" / "gateway" / "identity" / "secret.json"
    assert secret_file.is_file()
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    first = json.loads(secret_file.read_text(encoding="utf-8"))
    secret = first["secret_key_hex"]
    assert len(parse_secret(secret)) == 64
    assert len(pubkey_from_secret(secret)) == 64

    socket_dir = tmp_path / "hermes" / ".local" / "state" / "hermes-nostr-gateway"
    assert socket_dir.is_dir(), "the Nostr plugin's default socket directory exists before start"

    subprocess.run(["bash", str(HOOK)], env=env, check=True)
    assert json.loads(secret_file.read_text(encoding="utf-8")) == first, (
        "a second start keeps the identity: the key is never regenerated")


def test_the_hook_writes_the_volume_path_the_config_names(config, tmp_path):
    subprocess.run(
        ["bash", str(HOOK)],
        env={"PATH": "/usr/local/bin:/usr/bin:/bin",
             "APP_DATA_ROOT": str(tmp_path / "data"),
             "APP_HERMES_AGENT_DATA_DIR": str(tmp_path / "hermes")},
        check=True,
    )
    # The hook writes ${APP_DATA_DIR}/data/gateway/identity/secret.json, which compose
    # mounts at /var/lib/hermes-nostr-gateway — the path config.yaml names.
    assert config["identity"]["secret_file"] == VOLUME + "/identity/secret.json"
    assert (tmp_path / "data" / "gateway" / "identity" / "secret.json").is_file()


# -- nothing personal ships ------------------------------------------------------

def test_the_package_carries_no_real_keys_or_private_hosts():
    pattern = re.compile(r"(npub1[0-9a-z]{20,}|nsec1[0-9a-z]{20,}|[0-9a-f]{64}|day\.ag)")
    for path in sorted(PACKAGE.rglob("*")):
        if not path.is_file():
            continue
        assert not pattern.search(path.read_text(encoding="utf-8")), f"{path} carries a key or host"
    assert not pattern.search(PATCH.read_text(encoding="utf-8"))
