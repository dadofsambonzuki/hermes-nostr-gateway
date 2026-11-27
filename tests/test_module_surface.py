"""The bridge is four surfaces, and `ngit.py` is a reader again.

The split exists because `ngit.py` was the file every card edited: a card that added a
transition, a card that taught the bridge a new read and a card that changed a sentence all
landed in the same 5000 lines, so they conflicted with each other whatever the tooling did.
The measure that matters is not the line count for its own sake -- it is that those three
kinds of change now touch three different files.

The budget is the card's own ratchet: `ngit.py` under 2000 lines. It is deliberately a test
rather than a note, so the next five hundred lines have to argue with CI before they land
back in the read surface. The import rule is the other half: the fold, the config and the
report may not import `ngit`, because that is what keeps the graph acyclic and the pass free
to import all three.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src/hermes_nostr_gateway"

#: The card's budget. `ngit.py` was 5435 lines at the split's rebase parent.
NGIT_BUDGET = 2000


def parsed(module: str) -> ast.Module:
    return ast.parse((SRC / f"{module}.py").read_text(encoding="utf-8"))


def defined(module: str) -> set[str]:
    return {node.name for node in parsed(module).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}


def imported_from(module: str) -> set[str]:
    """The relative modules a file imports from (`ngit`, `ngit_fold`, ...)."""
    found: set[str] = set()
    for node in ast.walk(parsed(module)):
        if isinstance(node, ast.ImportFrom) and node.level and node.module:
            found.add(node.module)
    return found


def test_ngit_py_stays_a_reader() -> None:
    lines = len((SRC / "ngit.py").read_text(encoding="utf-8").splitlines())
    assert lines < NGIT_BUDGET, (
        f"ngit.py is {lines} lines, over its {NGIT_BUDGET}-line budget: a change that adds a "
        "transition belongs in ngit_pass, a read shape in ngit_fold, a sentence in ngit_report")


def test_each_surface_holds_its_own() -> None:
    assert "Sync" in defined("ngit_pass")
    assert "Sync" not in defined("ngit"), "the pass moved out of ngit.py"

    assert {"fold_repeats", "merge_feeds", "with_statuses", "_fold_root"} <= defined("ngit_fold")
    assert "fold_repeats" not in defined("ngit")

    assert {"Report", "review_body", "fix_body", "notice_message"} <= defined("ngit_report")
    assert "BridgeConfig" in defined("ngit_config")

    # The guard was already its own module before this split; it still is.
    assert {"guard", "release", "close", "approve"} <= defined("ngit_guard")


def test_the_lower_surfaces_do_not_import_the_reader() -> None:
    for module in ("ngit_fold", "ngit_config", "ngit_report"):
        assert "ngit" not in imported_from(module), (
            f"{module} imports ngit; the graph stays acyclic only while the lower surfaces "
            "depend on nothing above them")
    assert "ngit" in imported_from("ngit_pass")
    assert "ngit_pass" not in imported_from("ngit")
