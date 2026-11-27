"""User-visible text must follow the vocabulary of section 3 of the delivery brief.

Walks every string literal (docstrings excluded: they are developer text) in the modules that print or
return messages to users and rejects the retired words. Identifiers are not checked.
"""

import ast
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "remote_code_assistant"
SCANNED = ("cli", "client", "server", "sync", "domain", "security", "git", "config")
# Legacy configuration is the documented exception (it names the old keys on purpose).
EXEMPT = {"config/legacy.py", "config/loader.py", "server/runtime.py"}
# The deprecated names themselves legitimately appear where the aliases are declared.
DEPRECATION_SITES = {"client/commands/__init__.py", "cli/main.py", "client/commands/help.py"}

RETIRED = re.compile(r"\b(producer|consumer|change[ -]?sets?)\b", re.IGNORECASE)
FETCH = re.compile(r"\bfetch(ed|es|ing)?\b", re.IGNORECASE)


def literals(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            yield node.lineno, node.value


def files():
    for folder in SCANNED:
        for path in sorted((SRC / folder).rglob("*.py")):
            yield path.relative_to(SRC).as_posix(), path


@pytest.mark.parametrize("name, path", list(files()), ids=lambda value: value if isinstance(value, str) else "")
def test_no_retired_words_in_user_visible_strings(name, path):
    if name in EXEMPT:
        pytest.skip("documented legacy-configuration exception")
    offenders = [(line, text) for line, text in literals(path) if RETIRED.search(text)]
    assert not offenders, offenders
    if name not in DEPRECATION_SITES and not name.startswith("sync/") and name != "git/cmd.py":
        # ``git fetch`` is a real Git command in git/ and sync/; elsewhere "fetch" is the retired verb.
        offenders = [(line, text) for line, text in literals(path) if FETCH.search(text)]
        assert not offenders, offenders
