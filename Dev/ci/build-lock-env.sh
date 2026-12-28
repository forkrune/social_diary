#!/usr/bin/env bash
# Bash startup hook: also serialize the pinned packager's composite run steps.
if [[ "${RUNNER_ENVIRONMENT:-}" == self-hosted ]]; then
  # Re-enter the step without this hook so nested Bash processes cannot relock.
  exec env -u BASH_ENV flock --close --exclusive --timeout 300 \
    /run/lock/github-actions-build/build.lock \
    bash --noprofile --norc -e -o pipefail "$0" "$@"
fi
