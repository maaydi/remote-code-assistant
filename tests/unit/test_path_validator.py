import os
from pathlib import Path

import pytest
from conftest import can_symlink

from remote_code_assistant.domain.exceptions import PathValidationError, SymlinkTraversalError
from remote_code_assistant.security.path_validator import safe_join, validate_relative_path, validate_symlink_target


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "C:/Windows/system32/x.dll",
        "c:relative",
        "../outside.txt",
        "src/../../outside.txt",
        "src/./file.py",
        "src//file.py",
        "src\\..\\evil.py",
        ".git/hooks/pre-commit",
        "sub/.GIT/config",
        "nul\0byte",
        "",
    ],
)
def test_rejects_unsafe_paths(path):
    with pytest.raises(PathValidationError):
        validate_relative_path(path, windows=False)


@pytest.mark.parametrize("path", ["con", "src/aux.txt", "a:b", "trailing.", "x/.git.", "what?.txt"])
def test_rejects_windows_unrepresentable_paths(path):
    with pytest.raises(PathValidationError):
        validate_relative_path(path, windows=True)


@pytest.mark.parametrize("path", ["src/my file.py", "docs/résumé ✓.md", ".github/workflows/ci.yml", ".gitignore"])
def test_accepts_normal_paths(path):
    assert validate_relative_path(path, windows=True).as_posix() == path


def test_safe_join_stays_inside_root(tmp_path):
    assert safe_join(tmp_path, "a/b.txt") == tmp_path.resolve() / "a" / "b.txt"


def test_safe_join_refuses_symlinked_parent_directory(tmp_path):
    if not can_symlink(tmp_path):
        pytest.skip("symlinks not available")
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    os.symlink(outside, root / "link", target_is_directory=True)
    with pytest.raises(SymlinkTraversalError):
        safe_join(root, "link/evil.txt")


@pytest.mark.parametrize("target", ["../../etc/passwd", "/etc/passwd", "C:/x", "../.git/config", ""])
def test_symlink_targets_outside_project_are_rejected(tmp_path: Path, target):
    with pytest.raises(SymlinkTraversalError):
        validate_symlink_target(tmp_path, "dir/link", target)


def test_symlink_target_inside_project_is_accepted(tmp_path):
    validate_symlink_target(tmp_path, "dir/link", "../other/file.txt")
