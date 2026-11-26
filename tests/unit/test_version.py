import tomllib
from pathlib import Path

import pytest

import git_sync
import remote_code_assistant

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def test_every_module_reports_the_same_version():
    assert git_sync.__version__ == remote_code_assistant.__version__


@pytest.mark.skipif(not PYPROJECT.is_file(), reason="running outside a source checkout")
def test_runtime_version_matches_pyproject():
    declared = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    assert remote_code_assistant.__version__ == declared, (
        "installed package metadata is stale; run `pip install -e .` after changing the version"
    )
