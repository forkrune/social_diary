#!/usr/bin/env python3
"""Share independent lock-queue and native-work budgets across a CI job."""

from contextlib import contextmanager, nullcontext
import ctypes
import fcntl
import json
import math
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time


LOCK = Path("/run/lock/github-actions-build/build.lock")
QUEUE_SECONDS = 10800
WORK_SECONDS = 900


class Cancelled(Exception):
    def __init__(self, signum):
        self.status = 128 + signum


def save(path, state):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(state) + "\n", encoding="utf-8")
    pending.replace(path)


def cancel(signum, _frame):
    raise Cancelled(signum)


@contextmanager
def child_subreaper():
    # Linux reparents orphaned grandchildren to the nearest subreaper.
    # Register before launch so even a short-lived leader is covered.
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    PR_SET_CHILD_SUBREAPER, PR_GET_CHILD_SUBREAPER = 36, 37

    def configure(option, value):
        if prctl(option, value, 0, 0, 0) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))

    previous = ctypes.c_int()
    configure(PR_GET_CHILD_SUBREAPER, ctypes.byref(previous))
    try:
        configure(PR_SET_CHILD_SUBREAPER, 1)
        yield
    finally:
        configure(PR_SET_CHILD_SUBREAPER, previous.value)


def stop_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()
    # Delivery is asynchronous. Wait for adopted descendants in this
    # group only, including those reparented as their parents exit.
    while True:
        try:
            os.waitpid(-process.pid, 0)
        except ChildProcessError:
            return


def wait_for_exit(pid, deadline):
    # Observe exit without reaping the leader. Its PID must remain
    # reserved until killpg has targeted the owned group.
    pidfd = os.pidfd_open(pid)
    try:
        poller = select.poll()
        poller.register(pidfd, select.POLLIN)
        left = max(0, deadline - time.monotonic())
        return bool(poller.poll(math.ceil(left * 1000)))
    finally:
        os.close(pidfd)


def run_work(command, remaining):
    deadline = time.monotonic() + remaining
    # Defer CLI cancellation during launch and cleanup. Blocking signals
    # around Popen would pass the blocked mask on to the step itself.
    interrupted = None
    waiting = False

    def interrupt(signum, _frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = Cancelled(signum)
            if waiting:
                raise interrupted

    handled = [sig for sig in (signal.SIGINT, signal.SIGTERM)
               if signal.getsignal(sig) is cancel]
    with child_subreaper():
        try:
            for sig in handled:
                signal.signal(sig, interrupt)
            process = subprocess.Popen(command, start_new_session=True)
            try:
                try:
                    waiting = True
                    finished = interrupted is None and wait_for_exit(process.pid, deadline)
                finally:
                    waiting = False
            finally:
                stop_group(process)
        finally:
            for sig in handled:
                signal.signal(sig, cancel)
    if interrupted is not None:
        raise interrupted
    if not finished:
        print("Native work budget exhausted.", file=sys.stderr)
        return 124
    status = process.returncode
    return status if status >= 0 else 128 - status


def run(command, state_path, lock_path=LOCK, queue_seconds=QUEUE_SECONDS, work_seconds=WORK_SECONDS,
        lock_required=True):
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = {"queue_seconds": 0, "work_seconds": 0}
    for key in ("queue_seconds", "work_seconds"):
        value = state[key]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("Invalid persisted CI budget")
    work_left = work_seconds - state["work_seconds"]
    if work_left <= 0:
        print("Native work budget exhausted.", file=sys.stderr)
        return 124

    # r+ deliberately refuses to create the host-owner-provisioned lock.
    with (lock_path.open("r+") if lock_required else nullcontext()) as lock:
        if lock is not None:
            queue_left = max(0, queue_seconds - state["queue_seconds"])
            started = time.monotonic()
            contended = False
            try:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        if contended and time.monotonic() - started > queue_left:
                            print("Shared lock queue budget exhausted.", file=sys.stderr)
                            return 75
                        break
                    except BlockingIOError:
                        contended = True
                        left = queue_left - (time.monotonic() - started)
                        if left <= 0:
                            print("Shared lock queue budget exhausted.", file=sys.stderr)
                            return 75
                        time.sleep(min(0.1, left))
            finally:
                if contended:
                    state["queue_seconds"] += time.monotonic() - started
                save(state_path, state)

        started = time.monotonic()
        try:
            return run_work(command, work_left)
        finally:
            state["work_seconds"] += time.monotonic() - started
            save(state_path, state)


def main():
    mode = os.environ.get("SOCIAL_DIARY_BUILD_MODE", "locked")
    if mode not in ("locked", "light"):
        raise ValueError("SOCIAL_DIARY_BUILD_MODE must be locked or light")

    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    key = "-".join(os.environ[name] for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB"))
    if not key or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for character in key):
        raise ValueError("Invalid CI job identity")
    state_path = Path(subprocess.check_output(
        ["git", "rev-parse", "--git-path", f"social-diary-budget-{key}.json"], text=True).strip())
    return run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", *sys.argv[1:]], state_path,
               lock_required=mode == "locked")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Cancelled as error:
        sys.exit(error.status)
    except (OSError, ValueError, KeyError) as error:
        print(f"CI budget failed: {error}", file=sys.stderr)
        sys.exit(2)
