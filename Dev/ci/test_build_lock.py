import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HOOK = Path(__file__).with_name("build-lock-env.sh").resolve()


class BuildLockTests(unittest.TestCase):
    def run_step(self, runner, lock_status=0):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = root / "flock"
            fake.write_text('''#!/usr/bin/env bash
printf '%s\\n' "$@" > "$LOCK_LOG"
test -z "${BASH_ENV:-}" || exit 99
if [[ "$LOCK_STATUS" != 0 ]]; then exit "$LOCK_STATUS"; fi
shift 5
exec "$@"
''')
            fake.chmod(0o755)
            step = root / "step.sh"
            step.write_text('printf "step:%s:%s\\n" "$1" "${BASH_ENV:-unset}"\nbash -c \'echo child\'\n')
            log = root / "lock.log"
            result = subprocess.run(
                ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", str(step), "argument"],
                capture_output=True, text=True,
                env=dict(os.environ, BASH_ENV=str(HOOK), RUNNER_ENVIRONMENT=runner,
                         PATH=str(root) + os.pathsep + os.environ["PATH"],
                         LOCK_LOG=str(log), LOCK_STATUS=str(lock_status)))
            return result, log.read_text().splitlines() if log.exists() else []

    def test_self_hosted_step_and_children_run_once_under_lock(self):
        result, calls = self.run_step("self-hosted")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "step:argument:unset\nchild\n")
        self.assertEqual(calls[:6], ["--close", "--exclusive", "--timeout", "300",
                                    "/run/lock/github-actions-build/build.lock", "bash"])
        self.assertEqual(calls[-1], "argument")

    def test_hosted_step_does_not_require_host_lock(self):
        result, calls = self.run_step("github-hosted")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        self.assertTrue(result.stdout.startswith("step:argument:"))
        self.assertTrue(result.stdout.endswith("\nchild\n"))

    def test_lock_failure_stops_the_step(self):
        result, _ = self.run_step("self-hosted", lock_status=75)
        self.assertEqual(result.returncode, 75)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
