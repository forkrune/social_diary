#!/usr/bin/env bash
# Bash startup hook: share the work budget with the pinned composite packager.
if [[ "${RUNNER_ENVIRONMENT:-}" == self-hosted ]]; then
  # Remove the hook so nested Bash processes cannot re-enter the budget helper.
  exec env -u BASH_ENV python3 "${BASH_SOURCE[0]%/*}/build_budget.py" "$0" "$@"
fi
