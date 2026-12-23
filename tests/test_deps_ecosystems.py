"""The ecosystem table the dependency pipeline reads instead of assuming npm.

`test_deps_ecosystems` pins three things: which checkout gets which ecosystem, the exact
command each one runs to bump a named package (because that command is the whole difference
between "fixed" and "still vulnerable"), and the parsing that turns an osv-scanner report
into the list of packages worth bumping.
"""

from __future__ import annotations

import json

import pytest

from hermes_nostr_gateway import deps_ecosystems as eco


def a_checkout(tmp_path, *files):
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    return tmp_path


# -- detection -------------------------------------------------------------

@pytest.mark.parametrize("lockfile,expected", [
    ("uv.lock", "uv"),
    ("Cargo.lock", "cargo"),
    ("go.mod", "go"),
])
def test_each_lockfile_names_its_ecosystem(tmp_path, lockfile, expected):
    directory = a_checkout(tmp_path, lockfile)
    assert eco.detect(directory).name == expected


def test_a_checkout_with_no_supported_lockfile_detects_nothing(tmp_path):
    directory = a_checkout(tmp_path, "Assets/ProjectSettings/ProjectVersion.txt")
    assert eco.detect(directory) is None


def test_auto_prefers_npm_when_a_checkout_carries_both(tmp_path):
    """npm is the manifest its own scripts build, so it wins a mixed checkout."""
    directory = a_checkout(tmp_path, "package-lock.json", "uv.lock")
    assert eco.detect(directory).name == "npm"


def test_an_explicit_ecosystem_must_exist_in_the_checkout(tmp_path):
    directory = a_checkout(tmp_path, "uv.lock")
    with pytest.raises(eco.EcosystemError):
        eco.resolve(directory, "cargo")


def test_an_unknown_ecosystem_name_is_refused(tmp_path):
    directory = a_checkout(tmp_path, "uv.lock")
    with pytest.raises(eco.EcosystemError):
        eco.resolve(directory, "composer")


def test_an_unknown_ecosystem_lists_only_the_names_that_resolve(tmp_path):
    """The list names every ecosystem that resolves -- npm included, because it now does."""
    directory = a_checkout(tmp_path, "uv.lock")
    with pytest.raises(eco.EcosystemError) as exc:
        eco.resolve(directory, "composer")
    assert "(known: auto, npm, uv, cargo, go)" in str(exc.value)


def test_npm_is_refused_by_its_own_rule_not_as_an_unknown_name(tmp_path):
    """npm keeps the pipeline's own path, keyed on the pair this checkout does not have."""
    directory = a_checkout(tmp_path, "package.json")
    with pytest.raises(eco.EcosystemError) as exc:
        eco.resolve(directory, "npm")
    assert "package-lock.json" in str(exc.value)
    assert "unknown ecosystem" not in str(exc.value)


# -- the fixer -------------------------------------------------------------

def test_uv_upgrades_the_named_package_to_the_fixed_version(tmp_path):
    assert eco.UV.fix_commands(tmp_path, "aiohttp", "3.14.4") == (
        ("uv", "lock", "--upgrade-package", "aiohttp==3.14.4"),)


def test_cargo_updates_the_named_package_precisely(tmp_path):
    assert eco.CARGO.fix_commands(tmp_path, "time", "0.3.45") == (
        ("cargo", "update", "-p", "time", "--precise", "0.3.45"),)


def test_go_gets_the_module_and_tidies(tmp_path):
    assert eco.GO.fix_commands(tmp_path, "golang.org/x/net", "0.40.0") == (
        ("go", "get", "golang.org/x/net@v0.40.0"), ("go", "mod", "tidy"))


# -- the gates -------------------------------------------------------------

def test_uv_runs_tests_only_when_the_repository_has_them(tmp_path):
    bare = a_checkout(tmp_path / "bare", "uv.lock", "pyproject.toml")
    assert ("uv", "run", "pytest", "-q") not in eco.UV.gates(bare)

    tested = a_checkout(tmp_path / "tested", "uv.lock", "pyproject.toml", "tests/test_it.py")
    assert ("uv", "run", "pytest", "-q") in eco.UV.gates(tested)


def test_go_runs_tests_only_with_test_files(tmp_path):
    bare = a_checkout(tmp_path / "bare", "go.mod")
    assert not any("test" in gate for gate in eco.GO.gates(bare))

    tested = a_checkout(tmp_path / "tested", "go.mod", "pkg/a_test.go")
    assert ("go", "test", "./...") in eco.GO.gates(tested)


# -- what the scan says is fixable ----------------------------------------

def a_report(tmp_path, packages):
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"results": [{"packages": packages}]}), encoding="utf-8")
    return report


def a_package(name, severity, fixed=None, vid="GHSA-aaaa-bbbb-cccc"):
    events = [{"introduced": "0"}]
    if fixed:
        events.append({"fixed": fixed})
    return {
        "package": {"name": name, "version": "1.0.0"},
        "groups": [{"ids": [vid], "max_severity": str(severity)}],
        "vulnerabilities": [{
            "id": vid,
            "affected": [{"ranges": [{"type": "ECOSYSTEM", "events": events}]}],
        }],
    }


def test_a_fixable_advisory_names_the_package_and_its_fix(tmp_path):
    report = a_report(tmp_path, [a_package("aiohttp", 7.5, fixed="3.14.4")])
    assert eco.fixed_packages(report, 7) == [("aiohttp", "3.14.4")]


def test_an_advisory_below_the_floor_is_ignored(tmp_path):
    report = a_report(tmp_path, [a_package("aiohttp", 3.0, fixed="3.14.4")])
    assert eco.fixed_packages(report, 7) == []


def test_an_advisory_with_no_fixed_version_is_still_listed(tmp_path):
    """A human decision is not the same as nothing to do."""
    report = a_report(tmp_path, [a_package("zod", 9.0)])
    assert eco.fixed_packages(report, 7) == [("zod", None)]


def test_the_highest_fix_wins_when_two_advisories_name_one(tmp_path):
    report = a_report(tmp_path, [
        a_package("aiohttp", 8.0, fixed="3.14.2", vid="GHSA-1"),
        a_package("aiohttp", 7.5, fixed="3.14.4", vid="GHSA-2"),
    ])
    assert eco.fixed_packages(report, 7) == [("aiohttp", "3.14.4")]


def test_the_fix_is_taken_for_the_branch_the_installed_version_is_on(tmp_path):
    """vite 6.4.4's advisory names 6.4.6 for 6.x and 8.3.7 for 8.x: aim at 6.4.6.

    The highest fixed version across every branch asks for a major jump the advisory never
    called for, and npm refuses it on the peer range the installed version declares.
    """
    report = a_report(tmp_path, [{
        "package": {"name": "vite", "version": "6.4.4"},
        "groups": [{"ids": ["GHSA-vite"], "max_severity": "9.1"}],
        "vulnerabilities": [{"id": "GHSA-vite", "affected": [{"ranges": [
            {"type": "SEMVER", "events": [{"introduced": "8.3.0"}, {"fixed": "8.3.7"}]},
            {"type": "SEMVER", "events": [{"introduced": "4.0.0"}, {"fixed": "6.4.6"}]},
        ]}]}],
    }])
    assert eco.fixed_packages(report, 7) == [("vite", "6.4.6")]


def test_each_advisory_contributes_its_own_fix_and_the_highest_wins(tmp_path):
    report = a_report(tmp_path, [{
        "package": {"name": "cross-spawn", "version": "7.0.6"},
        "groups": [{"ids": ["GHSA-1", "GHSA-2"], "max_severity": "9.2"}],
        "vulnerabilities": [
            {"id": "GHSA-1", "affected": [{"ranges": [{"events": [
                {"introduced": "7.0.0"}, {"fixed": "7.1.0"}]}]}]},
            {"id": "GHSA-2", "affected": [{"ranges": [{"events": [
                {"introduced": "7.0.0"}, {"fixed": "7.1.1"}]}]}]},
        ],
    }])
    assert eco.fixed_packages(report, 7) == [("cross-spawn", "7.1.1")]


def test_a_fix_on_a_branch_the_installed_version_is_not_on_is_ignored(tmp_path):
    """An advisory listed for the package, but no span covers 6.4.4: a person decides."""
    report = a_report(tmp_path, [{
        "package": {"name": "vite", "version": "6.4.4"},
        "groups": [{"ids": ["GHSA-vite"], "max_severity": "9.1"}],
        "vulnerabilities": [{"id": "GHSA-vite", "affected": [{"ranges": [
            {"type": "SEMVER", "events": [{"introduced": "8.0.0"}, {"fixed": "8.3.7"}]}]}]}],
    }])
    assert eco.fixed_packages(report, 7) == [("vite", None)]


def test_an_unreadable_report_names_nothing(tmp_path):
    report = tmp_path / "report.json"
    report.write_text("not json", encoding="utf-8")
    assert eco.fixed_packages(report, 7) == []


# -- per-package proposals -------------------------------------------------

def test_slug_makes_a_scoped_package_branch_safe():
    assert eco.slug("@scope/name") == "scope-name"
    assert eco.slug("golang.org/x/net") == "golang-org-x-net"


def a_repo_with_manifest(tmp_path, manifest: dict):
    directory = tmp_path / "npm"
    directory.mkdir(exist_ok=True)
    (directory / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


def test_npm_installs_a_direct_dependency_at_the_fixed_version(tmp_path):
    # A direct dependency is named in package.json, so npm can move its range there and
    # the lockfile with it. `--no-save` was the old command and exited 0 changing nothing.
    directory = a_repo_with_manifest(tmp_path, {"dependencies": {"lodash": "^4.17.15"}})
    assert eco.NPM.fix_commands(directory, "lodash", "4.17.21") == (
        ("npm", "install", "--package-lock-only", "lodash@4.17.21"),)


def test_npm_updates_a_transitive_dependency_in_place(tmp_path):
    # Naming a transitive package in `npm install` adds it to the root manifest instead of
    # moving the nested copy; `npm update <pkg>` bumps every copy within its parents' range.
    directory = a_repo_with_manifest(tmp_path, {"dependencies": {"express": "^4.19.2"}})
    assert eco.NPM.fix_commands(directory, "lodash", "4.17.21") == (
        ("npm", "update", "--package-lock-only", "lodash"),)


def test_npm_gates_follow_the_scripts_the_repo_has(tmp_path):
    directory = tmp_path / "npm"
    directory.mkdir()
    (directory / "package.json").write_text(
        '{"scripts": {"build": "vite build", "test": "vitest run"}}', encoding="utf-8")
    assert eco.NPM.gates(directory) == (("npm", "run", "test"), ("npm", "run", "build"))


def test_npm_gates_fall_back_to_if_present(tmp_path):
    directory = tmp_path / "bare"
    directory.mkdir()
    (directory / "package.json").write_text("{}", encoding="utf-8")
    assert eco.NPM.gates(directory) == (("npm", "test", "--if-present"),)


# -- what the lockfile resolves to now ------------------------------------

def test_npm_versions_reads_every_copy_a_lockfile_carries(tmp_path):
    directory = tmp_path / "npm"
    directory.mkdir()
    (directory / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": {
        "": {"name": "example"},
        "node_modules/parse5": {"version": "7.3.0"},
        "node_modules/jsdom/node_modules/parse5": {"version": "8.1.1"},
        "node_modules/parse5-htmlparser2-tree-adapter": {"version": "7.0.0"},
    }}), encoding="utf-8")
    assert sorted(eco.NPM.versions(directory, "parse5")) == ["7.3.0", "8.1.1"]


def test_npm_versions_reads_a_scoped_package(tmp_path):
    directory = tmp_path / "npm"
    directory.mkdir()
    (directory / "package-lock.json").write_text(json.dumps({"packages": {
        "node_modules/@types/node": {"version": "20.16.11"},
    }}), encoding="utf-8")
    assert eco.NPM.versions(directory, "@types/node") == ["20.16.11"]


def test_npm_versions_of_an_unreadable_lockfile_are_empty(tmp_path):
    directory = tmp_path / "npm"
    directory.mkdir()
    (directory / "package-lock.json").write_text("not json", encoding="utf-8")
    assert eco.NPM.versions(directory, "lodash") == []


def test_uv_versions_reads_the_lockfile(tmp_path):
    directory = tmp_path / "uv"
    directory.mkdir()
    (directory / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "aiohttp"\nversion = "3.14.4"\n\n'
        '[[package]]\nname = "anyio"\nversion = "4.6.0"\n', encoding="utf-8")
    assert eco.UV.versions(directory, "aiohttp") == ["3.14.4"]


def test_cargo_versions_reads_the_lockfile(tmp_path):
    directory = tmp_path / "cargo"
    directory.mkdir()
    (directory / "Cargo.lock").write_text(
        'version = 4\n\n[[package]]\nname = "time"\nversion = "0.3.45"\n', encoding="utf-8")
    assert eco.CARGO.versions(directory, "time") == ["0.3.45"]


def test_go_versions_reads_both_require_forms(tmp_path):
    directory = tmp_path / "go"
    directory.mkdir()
    (directory / "go.mod").write_text(
        "module example.com/example\n\ngo 1.22\n\nrequire (\n"
        "\tgolang.org/x/net v0.40.0\n\tgolang.org/x/text v0.22.0 // indirect\n)\n\n"
        "require github.com/gin-gonic/gin v1.10.0\n", encoding="utf-8")
    assert eco.GO.versions(directory, "golang.org/x/net") == ["v0.40.0"]
    assert eco.GO.versions(directory, "golang.org/x/text") == ["v0.22.0"]
    assert eco.GO.versions(directory, "github.com/gin-gonic/gin") == ["v1.10.0"]


def test_go_versions_ignores_a_replace_block(tmp_path):
    directory = tmp_path / "go"
    directory.mkdir()
    (directory / "go.mod").write_text(
        "module example.com/example\n\nrequire golang.org/x/net v0.40.0\n\n"
        "replace (\n\tgolang.org/x/net => ../net\n)\n", encoding="utf-8")
    assert eco.GO.versions(directory, "golang.org/x/net") == ["v0.40.0"]


def test_at_least_compares_numeric_parts_not_strings():
    """A Go module pins `v0.40.0` while the advisory's floor names `0.40.0`.

    String equality called the exact fix stale, so every Go bump in per-package mode
    was discarded after its gates ran.
    """
    assert eco.at_least("v0.40.0", "0.40.0")
    assert eco.at_least("0.40.0", "v0.40.0")
    assert eco.at_least("v0.41.0", "0.40.0")
    assert eco.at_least("1.2.3", "1.2.3")
    assert not eco.at_least("v0.39.0", "0.40.0")
