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

def test_uv_upgrades_the_named_package_to_the_fixed_version():
    assert eco.UV.fix_commands("aiohttp", "3.14.4") == (
        ("uv", "lock", "--upgrade-package", "aiohttp==3.14.4"),)


def test_cargo_updates_the_named_package_precisely():
    assert eco.CARGO.fix_commands("time", "0.3.45") == (
        ("cargo", "update", "-p", "time", "--precise", "0.3.45"),)


def test_go_gets_the_module_and_tidies():
    assert eco.GO.fix_commands("golang.org/x/net", "0.40.0") == (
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


def test_an_unreadable_report_names_nothing(tmp_path):
    report = tmp_path / "report.json"
    report.write_text("not json", encoding="utf-8")
    assert eco.fixed_packages(report, 7) == []


# -- per-package proposals -------------------------------------------------

def test_slug_makes_a_scoped_package_branch_safe():
    assert eco.slug("@scope/name") == "scope-name"
    assert eco.slug("golang.org/x/net") == "golang-org-x-net"


def test_npm_bumps_one_package_in_the_lockfile_only():
    # --package-lock-only keeps node_modules out of it; --no-save keeps a transitive
    # package out of the manifest, so the proposal carries just the lockfile.
    assert eco.NPM.fix_commands("lodash", "4.17.21") == (
        ("npm", "install", "--package-lock-only", "--no-save", "lodash@4.17.21"),)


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
