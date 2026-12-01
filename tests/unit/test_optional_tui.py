import subprocess
import sys

CODE = """
import sys
sys.modules['prompt_toolkit'] = None  # an import of it now raises ImportError, as if it were not installed
import remote_code_assistant.cli.main as main
from remote_code_assistant.client import shell
assert 'remote_code_assistant.client.tui' not in sys.modules
print('ok')
"""


def test_the_core_package_does_not_need_prompt_toolkit():
    result = subprocess.run([sys.executable, "-c", CODE], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
