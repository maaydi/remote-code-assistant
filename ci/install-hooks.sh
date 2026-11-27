#!/usr/bin/env bash
# One-time setup per clone: use the versioned hooks in .githooks/.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
git config core.hooksPath .githooks
chmod +x .githooks/* ci/*.sh 2>/dev/null || true
echo "Git hooks installed (core.hooksPath=.githooks). The pre-commit hook runs the local CI."
