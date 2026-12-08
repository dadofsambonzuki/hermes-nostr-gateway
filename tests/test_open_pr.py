"""The open route: a worktree, a unique branch, a trailer, a push, and a read-back.

`scripts/open_pr.sh` exists because each of those is a trap: the clone the daemon serves must
not be switched, a branch name is the proposal's identity, a commit without a `Card:` trailer
is refused at merge hours later, and the push itself publishes. These tests run the real
script against a real local `origin` and a fake `ngit`, so the refusals are checked where they
happen -- before anything is pushed.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"

FAKE_NGIT = """#!/bin/sh
case "${1:-} ${2:-}" in
  "pr list")
    [ -n "${FAKE_NGIT_LIST:-}" ] && [ -f "$FAKE_NGIT_LIST" ] || exit 1
    cat "$FAKE_NGIT_LIST"
    ;;
  *) exit 1 ;;
esac
"""


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True)


def make(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A clone with a local bare `origin`, the two scripts, and a fake `ngit` beside them."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "master", str(origin)],
                   capture_output=True, check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "master", str(repo)], capture_output=True, check=True)
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "base", "-m", "Card: operator")
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "-u", "origin", "master")

    (repo / "scripts").mkdir()
    for name in ("open_pr.sh", "live_checkout_guard.sh"):
        shutil.copy2(SCRIPTS / name, repo / "scripts" / name)
        (repo / "scripts" / name).chmod(0o755)
    (repo / ".worktrees").mkdir()

    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "ngit").write_text(FAKE_NGIT, encoding="utf-8")
    (bindir / "ngit").chmod(0o755)
    return repo, bindir, origin


def env_for(bindir: Path, **extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("HERMES_KANBAN_")}
    env.update({
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "PYTHON": sys.executable,
    })
    env.update(extra)
    return env


def open_pr(repo: Path, bindir: Path, *args: str, **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(repo / "scripts" / "open_pr.sh"), *args],
                          cwd=repo, env=env_for(bindir, **extra),
                          capture_output=True, text=True, timeout=120)


def proposal(repo: Path, slug: str, *, trailer: str = "Card: operator",
             message: str = "a change") -> str:
    """A `pr/<slug>` branch with one commit; returns the short sha."""
    git(repo, "switch", "-q", "-c", f"pr/{slug}")
    (repo / "change.txt").write_text(f"{slug}\n", encoding="utf-8")
    git(repo, "add", "change.txt")
    command = ["commit", "-q", "-m", message]
    if trailer:
        command += ["-m", trailer]
    git(repo, *command)
    return git(repo, "rev-parse", "--short", "HEAD").stdout.strip()


def heads(origin: Path) -> list[str]:
    done = subprocess.run(["git", "-C", str(origin), "for-each-ref", "--format=%(refname:short)",
                           "refs/heads"], capture_output=True, text=True, check=True)
    return sorted(name for name in done.stdout.split() if name)


# -- start ---------------------------------------------------------------------

def test_start_needs_a_card_or_the_operator_flag(tmp_path):
    repo, bindir, _ = make(tmp_path)
    refused = open_pr(repo, bindir, "start", "a-slug")
    assert refused.returncode == 3, refused.stdout + refused.stderr
    assert "--card" in refused.stderr and "--operator" in refused.stderr
    assert not (repo / ".worktrees" / "pr-a-slug").exists()


def test_start_refuses_a_slug_that_is_not_one(tmp_path):
    repo, bindir, _ = make(tmp_path)
    refused = open_pr(repo, bindir, "start", "Not_A/Slug", "--operator")
    assert refused.returncode == 3, refused.stdout + refused.stderr
    assert "lowercase letters, digits and dashes" in refused.stderr


def test_start_leaves_the_clone_on_master_and_checks_out_a_proposal(tmp_path):
    repo, bindir, _ = make(tmp_path)
    started = open_pr(repo, bindir, "start", "a-slug", "--operator")
    assert started.returncode == 0, started.stdout + started.stderr
    worktree = repo / ".worktrees" / "pr-a-slug"
    assert worktree.is_dir()
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "pr/a-slug"
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "master", (
        "start moved the checkout the daemon serves")
    assert "scripts/open_pr.sh push a-slug" in started.stdout


def test_start_names_the_card_in_the_worktree_path(tmp_path):
    """The commit-msg hook reads the card from the path, so the path has to carry it."""
    repo, bindir, _ = make(tmp_path)
    started = open_pr(repo, bindir, "start", "a-slug", "--card", "t_1234abcd")
    assert started.returncode == 0, started.stdout + started.stderr
    worktree = repo / ".worktrees" / "t_1234abcd-a-slug"
    assert worktree.is_dir()
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "pr/a-slug"
    assert "Card: t_1234abcd" in started.stdout


@pytest.mark.parametrize("slug", ["taken"])
def test_start_refuses_a_branch_that_is_already_a_proposal(tmp_path, slug):
    repo, bindir, _ = make(tmp_path)
    git(repo, "branch", f"pr/{slug}")
    refused = open_pr(repo, bindir, "start", slug, "--operator")
    assert refused.returncode == 4, refused.stdout + refused.stderr
    assert "already exists" in refused.stderr


# -- push ----------------------------------------------------------------------

def test_push_refuses_the_base_branch(tmp_path):
    repo, bindir, _ = make(tmp_path)
    refused = open_pr(repo, bindir, "push")
    assert refused.returncode == 2, refused.stdout + refused.stderr
    assert "never the base branch" in refused.stderr
    assert heads(repo.parent / "origin.git") == ["master"]


def test_push_refuses_a_commit_with_no_card_trailer(tmp_path):
    repo, bindir, origin = make(tmp_path)
    proposal(repo, "no-card", trailer="")
    refused = open_pr(repo, bindir, "push", "no-card")
    assert refused.returncode == 6, refused.stdout + refused.stderr
    assert "no `Card:` trailer" in refused.stderr
    assert "pr/no-card" not in heads(origin), "a refused proposal was published anyway"


def test_push_refuses_a_trailer_that_names_no_card(tmp_path):
    repo, bindir, origin = make(tmp_path)
    proposal(repo, "bad-card", trailer="Card: t_zzz")
    refused = open_pr(repo, bindir, "push", "bad-card")
    assert refused.returncode == 6, refused.stdout + refused.stderr
    assert "names something that is not a card" in refused.stderr
    assert "pr/bad-card" not in heads(origin)


def test_push_refuses_a_dirty_checkout(tmp_path):
    repo, bindir, _ = make(tmp_path)
    proposal(repo, "dirty")
    (repo / "README.md").write_text("edited\n", encoding="utf-8")
    refused = open_pr(repo, bindir, "push", "dirty")
    assert refused.returncode == 7, refused.stdout + refused.stderr
    assert "uncommitted changes" in refused.stderr


def test_check_reads_the_proposal_and_pushes_nothing(tmp_path):
    repo, bindir, origin = make(tmp_path)
    proposal(repo, "dry")
    checked = open_pr(repo, bindir, "push", "dry", "--check")
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert "would push: pr/dry" in checked.stdout
    assert "pr/dry" not in heads(origin)


def test_push_publishes_and_reads_the_proposal_back(tmp_path):
    repo, bindir, origin = make(tmp_path)
    proposal(repo, "real")
    listing = tmp_path / "listing.json"
    ident = "nevent1" + "a" * 60
    listing.write_text(
        f'[{{"id": "{ident}", "branch": "pr/real(deadbeef)", "status": "open"}}]',
        encoding="utf-8")

    pushed = open_pr(repo, bindir, "push", "real", FAKE_NGIT_LIST=str(listing))

    assert pushed.returncode == 0, pushed.stdout + pushed.stderr
    assert "pr/real" in heads(origin), "the proposal was not pushed"
    assert ident in pushed.stdout
    assert "ngit pr view" in pushed.stdout


def test_a_second_push_needs_the_revision_flag(tmp_path):
    """A push to an existing proposal re-tips it, and the approval on the old tip goes stale."""
    repo, bindir, origin = make(tmp_path)
    proposal(repo, "again")
    git(repo, "push", "-q", "origin", "HEAD:refs/heads/pr/again")

    refused = open_pr(repo, bindir, "push", "again")

    assert refused.returncode == 4, refused.stdout + refused.stderr
    assert "--revision" in refused.stderr
    assert "ngit pr send" in refused.stderr


def test_a_push_that_no_proposal_reads_back_is_a_failure(tmp_path):
    repo, bindir, origin = make(tmp_path)
    proposal(repo, "silent")
    listing = tmp_path / "empty.json"
    listing.write_text("[]", encoding="utf-8")

    unconfirmed = open_pr(repo, bindir, "push", "silent", FAKE_NGIT_LIST=str(listing))

    assert unconfirmed.returncode == 5, unconfirmed.stdout + unconfirmed.stderr
    assert "no open proposal on this branch could be read back" in unconfirmed.stderr


def test_without_the_checker_the_push_says_it_could_not_read_back(tmp_path):
    """Missing tooling is reported, not turned into a failure of a push that did land."""
    repo, bindir, origin = make(tmp_path)
    proposal(repo, "nocheck")

    pushed = open_pr(repo, bindir, "push", "nocheck", PYTHON="/nonexistent/python")

    assert pushed.returncode == 0, pushed.stdout + pushed.stderr
    assert "read back: skipped" in pushed.stdout
    assert "pr/nocheck" in heads(origin)


# -- the join ------------------------------------------------------------------

def plant_hng(repo: Path, log: Path, *, fail: bool = False) -> None:
    """A stand-in for `$VENV/bin/hng`, at the path the script's default resolves to."""
    target = repo / ".venv" / "bin" / "hng"
    target.parent.mkdir(parents=True, exist_ok=True)
    record = f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
    if fail:
        answer = ("echo 'ngit link: the thread on 1234abcd could not be read' >&2\n"
                  "exit 1\n")
    else:
        answer = ("echo 'link-record nevent1aaa <-> 1234abcd | issue thread: event e on 2/2 relays'\n")
    target.write_text("#!/bin/sh\n" + record + answer, encoding="utf-8")
    target.chmod(0o755)


def _listed(tmp_path: Path, branch: str, ident: str = "nevent1aaa") -> str:
    listing = tmp_path / "listing.json"
    listing.write_text(f'[{{"id": "{ident}", "branch": "{branch}(deadbeef)", '
                       '"status": "open"}]', encoding="utf-8")
    return str(listing)


def test_a_push_publishes_the_join_after_the_read_back(tmp_path):
    """The join: the cards the commits name are what says which issue the proposal answers."""
    repo, bindir, origin = make(tmp_path)
    proposal(repo, "linked", trailer="Card: t_1234abcd")
    log = tmp_path / "hng.log"
    plant_hng(repo, log)

    pushed = open_pr(repo, bindir, "push", "linked", FAKE_NGIT_LIST=_listed(tmp_path, "pr/linked"))

    assert pushed.returncode == 0, pushed.stdout + pushed.stderr
    call = log.read_text(encoding="utf-8").strip()
    assert "ngit link --pr nevent1aaa" in call
    assert "--card t_1234abcd" in call
    assert "issue thread: event e" in pushed.stdout


def test_an_operator_commit_names_no_card_and_linking_is_skipped(tmp_path):
    """`Card: operator` is not a card: there is no issue to join the proposal to."""
    repo, bindir, _ = make(tmp_path)
    proposal(repo, "mine")
    log = tmp_path / "hng.log"
    plant_hng(repo, log)

    pushed = open_pr(repo, bindir, "push", "mine", FAKE_NGIT_LIST=_listed(tmp_path, "pr/mine"))

    assert pushed.returncode == 0, pushed.stdout + pushed.stderr
    assert not log.exists(), "an operator's proposal was linked to a card's issue"


def test_a_join_that_did_not_publish_is_a_note_not_a_failed_push(tmp_path):
    """The proposal is published; a re-push would be a revision and stale the verdict."""
    repo, bindir, origin = make(tmp_path)
    proposal(repo, "unjoined", trailer="Card: t_1234abcd")
    log = tmp_path / "hng.log"
    plant_hng(repo, log, fail=True)

    pushed = open_pr(repo, bindir, "push", "unjoined",
                     FAKE_NGIT_LIST=_listed(tmp_path, "pr/unjoined"))

    assert pushed.returncode == 0, pushed.stdout + pushed.stderr
    assert "pr/unjoined" in heads(origin)
    assert "the proposal is published; the issue link did not" in pushed.stderr
    assert "could not be read" in pushed.stderr
    assert "retry: hng ngit link --pr nevent1aaa --card t_1234abcd" in pushed.stderr
