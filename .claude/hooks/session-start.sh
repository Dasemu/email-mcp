#!/usr/bin/env bash
# Claude Code SessionStart hook.
# Cloud sessions (CLAUDE_CODE_REMOTE=true) start from a fresh clone: install the
# dependencies so the CI hooks can run. Local sessions: do nothing.
set -uo pipefail

[[ "${CLAUDE_CODE_REMOTE:-}" == "true" ]] || exit 0
cd "${CLAUDE_PROJECT_DIR:-.}" || exit 0

ci=".github/scripts/ci.sh"
[[ -f "$ci" ]] || exit 0

# Add repo-specific setup here (system packages, toolchains) before the install.

if ! out="$(bash "$ci" install 2>&1)"; then
  # Do not block the session; tell Claude so it can report or fix it.
  echo "session-start.sh: dependency install failed; CI hooks may fail. Last lines:"
  tail -n 40 <<<"$out"
fi
exit 0
