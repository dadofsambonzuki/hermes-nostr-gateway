"""The decision log merges by union, and the merge route is the path that uses it.

`docs/decisions.md` is append-only by convention: every card adds its section at the end. Two
cards that do it at once produce a conflict git cannot resolve, because both hunks replace the
same tail. `.gitattributes` says `merge=union` for that one file, so a three-way merge keeps
both sides' lines and the reader gets both decisions.

Two things have to be true, and both are pinned here:

* the attribute is where git looks for it (`git check-attr` on this checkout), so a rename or
  a move of the file cannot quietly drop it;
* a merge between two appends really does keep both sections -- and so does the **patch
  route**, which is the one this repository uses. `ngit pr apply` replays a proposal's patches
  with `git am`, which applies textually and refuses a hunk whose context moved; `git am -3`
  reconstructs the base tree and does a real three-way merge, so the union driver applies.
  `scripts/merge_pr.sh` retries a failed apply that way; the last test here is the reason.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from git_sandbox import clean_env, git, make_clone

REPO = Path(__file__).resolve().parents[1]
DECISIONS = "docs/decisions.md"

#: What the two sides append. Distinct headings and bodies, so "both present" is checkable
#: without depending on the order a union merge happens to pick.
ONE = "\n## A decision one card made\n\nThe first card's reasoning.\n"
TWO = "\n## A decision another card made\n\nThe second card's reasoning.\n"


def seed(tmp_path: Path) -> Path:
    """A clone carrying this repository's own `.gitattributes` and a decision log."""
    made = make_clone(tmp_path)
    (made.repo / ".gitattributes").write_text((REPO / ".gitattributes").read_text(),
                                              encoding="utf-8")
    (made.repo / "docs").mkdir()
    (made.repo / DECISIONS).write_text("# Decisions\n\n## The first decision\n\nWhy it was made.\n",
                                       encoding="utf-8")
    git(made.repo, "add", ".gitattributes", DECISIONS)
    git(made.repo, "commit", "-qm", "seed")
    git(made.repo, "push", "-q", "origin", "HEAD:refs/heads/master")
    return made.repo


def append(repo: Path, branch: str, text: str) -> str:
    git(repo, "checkout", "-q", "-B", branch, "master")
    with (repo / DECISIONS).open("a", encoding="utf-8") as handle:
        handle.write(text)
    git(repo, "commit", "-qam", f"{branch}: append a decision")
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def test_the_decision_log_is_a_union_merge_here() -> None:
    attribute = git(REPO, "check-attr", "merge", DECISIONS).stdout.strip()
    assert attribute == f"{DECISIONS}: merge: union", attribute


def test_two_appended_sections_both_survive_a_merge(tmp_path: Path) -> None:
    repo = seed(tmp_path)
    append(repo, "one", ONE)
    append(repo, "two", TWO)

    merged = git(repo, "merge", "--no-edit", "one", check=False)

    assert merged.returncode == 0, merged.stderr
    text = (repo / DECISIONS).read_text(encoding="utf-8")
    assert "## A decision one card made" in text
    assert "The first card's reasoning." in text
    assert "## A decision another card made" in text
    assert "The second card's reasoning." in text
    assert "<<<<<<<" not in text and ">>>>>>>" not in text


def test_the_patch_route_needs_a_three_way_merge_and_union_lands_both(
        tmp_path: Path) -> None:
    """The route `ngit pr apply` takes: replay patches with `git am`, as the script does."""
    repo = seed(tmp_path)
    append(repo, "one", ONE)
    append(repo, "two", TWO)
    patches = tmp_path / "patches"
    patches.mkdir()
    for branch in ("one", "two"):
        git(repo, "checkout", "-q", "master")
        result = git(repo, "format-patch", "-q", "--stdout", f"master..{branch}")
        (patches / f"{branch}.mbox").write_text(result.stdout, encoding="utf-8")

    git(repo, "checkout", "-q", "master")
    first = subprocess.run(["git", "am", str(patches / "one.mbox")], cwd=repo, env=clean_env(),
                           capture_output=True, text=True, timeout=60)
    assert first.returncode == 0, first.stderr
    textual = subprocess.run(["git", "am", str(patches / "two.mbox")], cwd=repo,
                             env=clean_env(), capture_output=True, text=True, timeout=60)
    assert textual.returncode != 0, "the plain apply was expected to refuse a moved hunk"
    subprocess.run(["git", "am", "--abort"], cwd=repo, env=clean_env(), check=False,
                   capture_output=True, timeout=60)

    merged = subprocess.run(["git", "am", "-3", str(patches / "two.mbox")], cwd=repo,
                            env=clean_env(), capture_output=True, text=True, timeout=60)

    assert merged.returncode == 0, merged.stderr
    text = (repo / DECISIONS).read_text(encoding="utf-8")
    assert "## A decision one card made" in text
    assert "A decision another card made" in text
