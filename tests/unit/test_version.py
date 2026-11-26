import tomllib
from pathlib import Path

import pytest

import remote_code_assistant

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


@pytest.mark.skipif(not PYPROJECT.is_file(), reason="running outside a source checkout")
def test_runtime_version_matches_pyproject():
    declared = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    assert remote_code_assistant.__version__ == declared, (
        "installed package metadata is stale; run `pip install -e .` after changing the version"
    )
