import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


HOOK = Path(__file__).with_name("build-lock-env.sh").resolve()
spec = importlib.util.spec_from_file_location("build_budget", HOOK.with_name("build_budget.py"))
budget = importlib.util.module_from_spec(spec)
spec.loader.exec_module(budget)


class BuildLockTests(unittest.TestCase):
    def run_step(self, runner, body=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = root / "python3"
            fake.write_text('''#!/usr/bin/env bash
printf '%s\\n' "$@" > "$LOCK_LOG"
test -z "${BASH_ENV:-}" || exit 99
shift
exec bash --noprofile --norc -e -o pipefail "$@"
''')
            fake.chmod(0o755)
            step = root / "step.sh"
            step.write_text(body or 'printf "step:%s:%s\\n" "$1" "${BASH_ENV:-unset}"\nbash -c \'echo child\'\n')
            log = root / "lock.log"
            result = subprocess.run(
                ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", str(step), "argument"],
                capture_output=True, text=True,
                env=dict(os.environ, BASH_ENV=str(HOOK), RUNNER_ENVIRONMENT=runner,
                         PATH=str(root) + os.pathsep + os.environ["PATH"],
                         LOCK_LOG=str(log)))
            return result, log.read_text().splitlines() if log.exists() else []

    def test_self_hosted_step_and_children_run_once_under_lock(self):
        result, calls = self.run_step("self-hosted")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "step:argument:unset\nchild\n")
        self.assertEqual(Path(calls[0]), HOOK.with_name("build_budget.py"))
        self.assertEqual(calls[-1], "argument")

    def test_hosted_step_does_not_require_host_lock(self):
        result, calls = self.run_step("github-hosted")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        self.assertTrue(result.stdout.startswith("step:argument:"))
        self.assertTrue(result.stdout.endswith("\nchild\n"))

    def test_hosted_publication_guard_failure_is_not_bypassed(self):
        result, calls = self.run_step("github-hosted", 'echo "publication blocked" >&2\nexit 7\n')
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stderr, "publication blocked\n")
        self.assertEqual(result.stdout, "")
        self.assertEqual(calls, [])


class BudgetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.lock = self.root / "build.lock"
        self.lock.touch()
        self.state = self.root / "budget.json"

    def run_budget(self, command=(), **kwargs):
        return budget.run(command, self.state, lock_path=self.lock, **kwargs)

    def test_native_work_budget_is_shared_by_steps_and_does_not_reset(self):
        now = [0]
        allowances = []

        def work(_command, remaining):
            allowances.append(remaining)
            now[0] += 6 if len(allowances) == 1 else 4
            return 0

        with patch.object(budget.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(budget, "run_work", side_effect=work):
            self.assertEqual(self.run_budget(work_seconds=10), 0)
            self.assertEqual(self.run_budget(work_seconds=10), 0)
            self.assertEqual(self.run_budget(work_seconds=10), 124)
        self.assertEqual(allowances, [10, 4])
        self.assertEqual(json.loads(self.state.read_text())["work_seconds"], 10)

    def test_queue_budget_is_cumulative_and_does_not_consume_work_budget(self):
        now = [0]
        allowances = []

        def work(_command, remaining):
            allowances.append(remaining)
            return 0

        def sleep(seconds):
            now[0] += seconds

        with patch.object(budget.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(budget.time, "sleep", side_effect=sleep), \
                patch.object(budget, "run_work", side_effect=work):
            with patch.object(budget.fcntl, "flock", side_effect=[BlockingIOError, None]):
                self.assertEqual(self.run_budget(queue_seconds=0.15, work_seconds=10), 0)
            with patch.object(budget.fcntl, "flock", side_effect=BlockingIOError):
                self.assertEqual(self.run_budget(queue_seconds=0.15, work_seconds=10), 75)
            state = json.loads(self.state.read_text())
            self.assertAlmostEqual(state["queue_seconds"], 0.15)
            self.assertEqual(state["work_seconds"], 0)
            with patch.object(budget.fcntl, "flock"):
                self.assertEqual(self.run_budget(queue_seconds=0.15, work_seconds=10), 0)
        self.assertEqual(allowances, [10, 10])

    def test_real_lock_contention_expires_without_running_native_work(self):
        with self.lock.open("r+") as held:
            budget.fcntl.flock(held, budget.fcntl.LOCK_EX | budget.fcntl.LOCK_NB)
            self.assertEqual(self.run_budget([sys.executable, "-c", "raise SystemExit(99)"],
                                             queue_seconds=0.05), 75)
        state = json.loads(self.state.read_text())
        self.assertGreaterEqual(state["queue_seconds"], 0.05)
        self.assertEqual(state["work_seconds"], 0)

    def test_light_work_runs_with_global_lock_held_and_keeps_aggregate_budget(self):
        with self.lock.open("r+") as held:
            budget.fcntl.flock(held, budget.fcntl.LOCK_EX | budget.fcntl.LOCK_NB)
            self.assertEqual(self.run_budget([sys.executable, "-c", "raise SystemExit(7)"],
                                             queue_seconds=0, lock_required=False), 7)
            state = json.loads(self.state.read_text())
            self.assertEqual(state["queue_seconds"], 0)
            self.assertGreater(state["work_seconds"], 0)
            state["work_seconds"] = 900
            self.state.write_text(json.dumps(state))
            self.assertEqual(self.run_budget([sys.executable, "-c", "raise SystemExit(99)"],
                                             lock_required=False), 124)
            with self.lock.open("r+") as other, self.assertRaises(BlockingIOError):
                budget.fcntl.flock(other, budget.fcntl.LOCK_EX | budget.fcntl.LOCK_NB)

    def test_expired_work_kills_descendants_before_releasing_host_lock(self):
        child_pid = self.root / "child.pid"
        command = [
            sys.executable, "-c",
            "import pathlib, subprocess, sys, time; "
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid)); time.sleep(30)",
            str(child_pid)]
        for lock_required in (True, False):
            with self.subTest(lock_required=lock_required):
                self.state.unlink(missing_ok=True)
                child_pid.unlink(missing_ok=True)
                self.assertEqual(self.run_budget(command, work_seconds=0.5,
                                                 lock_required=lock_required), 124)
                self.assertTrue(child_pid.exists())
                proc = Path("/proc") / child_pid.read_text()
                if proc.exists():
                    self.assertEqual((proc / "stat").read_text().split()[2], "Z")
                self.assertEqual(self.run_budget([sys.executable, "-c", "raise SystemExit(99)"],
                                                 work_seconds=0.5,
                                                 lock_required=lock_required), 124)
                with self.lock.open("r+") as lock:
                    budget.fcntl.flock(lock, budget.fcntl.LOCK_EX | budget.fcntl.LOCK_NB)

    def test_reap_owned_group_before_unlock_even_when_leader_succeeds(self):
        # A short-lived leader leaves two sleepers in its group. Check at
        # the final budget write, while an independent opener is still excluded.
        marker = self.root / "children"
        command = [sys.executable, "-c", """
import pathlib, subprocess, sys
children = [subprocess.Popen(["sleep", "30"]) for _ in range(2)]
pathlib.Path(sys.argv[1]).write_text(" ".join(str(p.pid) for p in children))
""", str(marker)]
        save = budget.save

        def check_cleanup(path, state):
            if state["work_seconds"]:
                with self.lock.open("r+") as other, self.assertRaises(BlockingIOError):
                    budget.fcntl.flock(other, budget.fcntl.LOCK_EX | budget.fcntl.LOCK_NB)
                for pid in marker.read_text().split():
                    self.assertFalse((Path("/proc") / pid).exists(), "unreaped group member")
            save(path, state)

        with subprocess.Popen(["sleep", "30"]) as unrelated:
            try:
                with patch.object(budget, "save", side_effect=check_cleanup):
                    self.assertEqual(self.run_budget(command), 0)
                self.assertIsNone(unrelated.poll())
            finally:
                unrelated.kill()

    def test_cancellation_during_launch_and_cleanup_keeps_ownership(self):
        # Deliver signals at the two handoffs without relying on a scheduler.
        real_popen = subprocess.Popen
        real_killpg = os.killpg
        children = []

        def launch(*args, **kwargs):
            children.append(real_popen(*args, **kwargs))
            budget.signal.raise_signal(budget.signal.SIGTERM)
            return children[-1]

        def terminate(group, sig):
            self.assertEqual(group, children[-1].pid)
            self.assertIsNone(children[-1].returncode)
            budget.signal.raise_signal(budget.signal.SIGINT)
            real_killpg(group, sig)

        for sig in (budget.signal.SIGTERM, budget.signal.SIGINT):
            previous = budget.signal.signal(sig, budget.cancel)
            self.addCleanup(budget.signal.signal, sig, previous)
        try:
            with patch.object(subprocess, "Popen", side_effect=launch), \
                    patch.object(os, "killpg", side_effect=terminate), \
                    self.assertRaises(budget.Cancelled) as caught:
                self.run_budget(["sleep", "30"])
            self.assertEqual(caught.exception.status, 143)
            self.assertEqual(children[0].returncode, -budget.signal.SIGKILL)
            self.assertGreater(json.loads(self.state.read_text())["work_seconds"], 0)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait()

    def test_work_failure_keeps_exit_status_and_charges_the_shared_budget(self):
        self.assertEqual(self.run_budget([sys.executable, "-c", "raise SystemExit(7)"]), 7)
        self.assertGreater(json.loads(self.state.read_text())["work_seconds"], 0)

    def cli(self, step, work_seconds=0.7, mode="locked"):
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True, capture_output=True)
        bootstrap = '''
import functools, importlib.util, sys
spec = importlib.util.spec_from_file_location("budget", sys.argv[1])
budget = importlib.util.module_from_spec(spec)
spec.loader.exec_module(budget)
budget.run = functools.partial(budget.run, lock_path=budget.Path(sys.argv[2]), work_seconds=float(sys.argv[4]))
sys.argv = [sys.argv[1], sys.argv[3]]
try:
    status = budget.main()
except budget.Cancelled as error:
    status = error.status
sys.exit(status)
'''
        command = [sys.executable, "-c", bootstrap, str(HOOK.with_name("build_budget.py")),
                   str(self.lock), str(step), str(work_seconds)]
        env = dict(os.environ, GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1", GITHUB_JOB="test",
                   SOCIAL_DIARY_BUILD_MODE=mode)
        env.pop("BASH_ENV", None)
        return command, env

    def test_explicit_light_cli_runs_without_accessing_held_managed_lock(self):
        step = self.root / "step.sh"
        step.write_text("echo completed\n")
        command, env = self.cli(step, mode="light")
        with self.lock.open("r+") as held:
            budget.fcntl.flock(held, budget.fcntl.LOCK_EX | budget.fcntl.LOCK_NB)
            result = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True,
                                    timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "completed\n")
        state = json.loads((self.root / ".git/social-diary-budget-1-1-test.json").read_text())
        self.assertEqual(state["queue_seconds"], 0)
        self.assertGreater(state["work_seconds"], 0)

    def test_unknown_work_mode_is_rejected_before_running_native_step(self):
        step = self.root / "step.sh"
        step.write_text("echo must-not-run\n")
        env = dict(os.environ, GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1", GITHUB_JOB="test",
                   SOCIAL_DIARY_BUILD_MODE="ligth")
        result = subprocess.run([sys.executable, str(HOOK.with_name("build_budget.py")), str(step)],
                                cwd=self.root, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("SOCIAL_DIARY_BUILD_MODE must be locked or light", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.state.exists())

    def test_separate_hook_processes_share_the_job_work_deadline(self):
        step = self.root / "step.sh"
        step.write_text("sleep 0.4\nprintf 'completed\\n'\n")
        command, env = self.cli(step)
        first = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=5)
        second = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, "completed\n")
        self.assertEqual(second.returncode, 124, second.stderr)
        self.assertEqual(second.stdout, "")

    def test_cancellation_stops_native_processes_before_unlocking(self):
        step = self.root / "step.sh"
        step.write_text("echo $$ > child.pid\nsleep 30\n")
        command, env = self.cli(step, work_seconds=30)
        process = subprocess.Popen(command, cwd=self.root, env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        try:
            child_pid = self.root / "child.pid"
            deadline = time.monotonic() + 5
            while (not child_pid.exists() or not child_pid.read_text().strip()) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(child_pid.exists())
            with self.lock.open("r+") as lock, self.assertRaises(BlockingIOError):
                budget.fcntl.flock(lock, budget.fcntl.LOCK_EX | budget.fcntl.LOCK_NB)
            process.terminate()
            _, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 143, stderr)
            proc = Path("/proc") / child_pid.read_text().strip()
            if proc.exists():
                self.assertEqual((proc / "stat").read_text().split()[2], "Z")
            with self.lock.open("r+") as lock:
                budget.fcntl.flock(lock, budget.fcntl.LOCK_EX | budget.fcntl.LOCK_NB)
        finally:
            if child_pid.exists() and child_pid.read_text().strip():
                try:
                    os.killpg(int(child_pid.read_text()), budget.signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)

    def test_invalid_budget_state_does_not_reset_the_job_allowance(self):
        self.state.write_text('{"queue_seconds": 0, "work_seconds": -1}')
        with patch.object(budget, "run_work") as work, self.assertRaises(ValueError):
            self.run_budget()
        work.assert_not_called()

    def test_missing_host_lock_is_not_created(self):
        self.lock.unlink()
        with self.assertRaises(FileNotFoundError):
            self.run_budget()
        self.assertFalse(self.lock.exists())

    def test_light_work_does_not_require_or_create_host_lock(self):
        self.lock.unlink()
        self.assertEqual(self.run_budget([sys.executable, "-c", "raise SystemExit(0)"],
                                         lock_required=False), 0)
        self.assertFalse(self.lock.exists())


if __name__ == "__main__":
    unittest.main()
