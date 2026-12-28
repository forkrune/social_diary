#!/usr/bin/env bash
# Bash startup hook: also serialize the pinned packager's composite run steps.
if [[ "${RUNNER_ENVIRONMENT:-}" == self-hosted ]]; then
  # Re-enter the step without this hook so nested Bash processes cannot relock.
  exec env -u BASH_ENV python3 "${BASH_SOURCE[0]%/*}/build_budget.py" "$0" "$@"
fi
