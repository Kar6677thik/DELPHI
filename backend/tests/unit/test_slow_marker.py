"""Every test behind ``DELPHI_RUN_SLOW`` carries the ``slow`` marker (docs/21 §1, #514).

The nightly runs ``pytest -m slow``. A test that skips itself on the variable but has no marker is
skipped by PR CI and never picked by the nightly, so it runs nowhere, and nothing says so.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
VARIABLE = "DELPHI_RUN_" + "SLOW"  # split, so this file holds no read of it
CONFTEST = TESTS / "conftest.py"  # skips the marked tests when the variable is unset


def _reads(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Constant) and n.value == VARIABLE for n in ast.walk(node))


def _marked_slow(node: ast.AST) -> bool:
    decorators = getattr(node, "decorator_list", [])
    return any(ast.unparse(d) == "pytest.mark.slow" for d in decorators)


def unmarked(source: str) -> Iterator[int]:
    """Lines of the top-level statements that use the variable outside a ``slow`` test."""
    for node in ast.parse(source).body:
        if _reads(node) and not _marked_slow(node):
            yield node.lineno


def test_every_test_that_reads_the_variable_is_marked_slow() -> None:
    found = [
        f"{path.relative_to(TESTS).as_posix()}:{line}"
        for path in sorted(TESTS.rglob("*.py"))
        if path != CONFTEST
        for line in unmarked(path.read_text(encoding="utf-8"))
    ]
    assert not found, f"add @pytest.mark.slow, or the nightly never runs them: {found}"


def test_the_check_sees_an_unmarked_test() -> None:
    skip = f'@pytest.mark.skipif(os.environ.get("{VARIABLE}") != "1", reason="slow")\n'
    test = "def test_x() -> None: ...\n"
    assert list(unmarked(skip + test))
    assert not list(unmarked("@pytest.mark.slow\n" + skip + test))
    assert list(unmarked(f'SLOW = os.environ.get("{VARIABLE}")\n' + test))
