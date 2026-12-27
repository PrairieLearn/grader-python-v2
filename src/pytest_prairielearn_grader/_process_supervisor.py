"""
Stops every process that a sandbox started, on Linux.

Student code can start processes that outlive the sandbox, including in a new session, where killing
the sandbox's process group wouldn't reach them. Killing everything owned by the sandbox's user would
also stop other sandboxes that are still in use, such as a module_sandbox.

Instead, each sandbox runs under its own supervisor process, which is a "child subreaper": when a
process below it loses its parent, the kernel makes it a child of the supervisor. A process can't leave
this tree, so once the supervisor has no children left, nothing the sandbox started is running.
"""

import ctypes
import os
import signal
import time
import traceback
from contextlib import suppress
from multiprocessing.connection import Connection
from typing import NoReturn

# From <linux/prctl.h>
_PR_SET_CHILD_SUBREAPER = 36
# Seconds to wait before looking for children again, when none of them have exited yet.
_REAP_INTERVAL = 0.001


def fork_supervised(conn: Connection) -> None:
    """
    Fork, and return only in the child, which goes on to be the sandbox.

    The calling process becomes the sandbox's supervisor. It keeps its privileges, so the sandbox can't
    signal it once the sandbox drops its own. It runs until the sandbox exits or it receives SIGTERM.
    Then it kills everything the sandbox started, and exits the same way the sandbox did, so the grader
    can still tell why the sandbox stopped.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_CHILD_SUBREAPER, ctypes.c_ulong(1), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)) != 0:
        raise OSError(ctypes.get_errno(), "Could not make the sandbox's supervisor a subreaper")

    # Block these before forking, so that one arriving at any point from here on is kept for sigwait.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    signals = {signal.SIGTERM, signal.SIGCHLD}
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, signals)

    sandbox_pid = os.fork()
    if sandbox_pid == 0:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        return

    try:
        # The grader learns that the sandbox stopped when every copy of its end of the pipe is closed.
        conn.close()
        exit_statuses: dict[int, int] = {}
        while sandbox_pid not in exit_statuses and signal.sigwait(signals) != signal.SIGTERM:
            _reap_children(exit_statuses)
        _kill_descendants(exit_statuses)
        _exit_like(os.waitstatus_to_exitcode(exit_statuses[sandbox_pid]))
    except BaseException:
        traceback.print_exc()
    finally:
        # Never return into the sandbox's code, which would run with the supervisor's privileges.
        os._exit(1)


def _reap_children(exit_statuses: dict[int, int]) -> bool:
    """Collect the children that have exited. Return whether any children are left."""
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return False
        if pid == 0:
            return True
        exit_statuses[pid] = status


def _kill_descendants(exit_statuses: dict[int, int]) -> None:
    """
    Kill children until there are none left. Killing one makes its own children ours, so this reaches
    every descendant. It only signals direct children: nothing else can reap those, so their pids can't
    have been reused. The grader limits how long this can take.
    """
    while _reap_children(exit_statuses):
        for pid in _child_pids():
            # Without root, a child running a setuid program can't be signalled.
            with suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(_REAP_INTERVAL)


def _child_pids() -> list[int]:
    own_pid = os.getpid()
    children = []
    for entry in os.listdir("/proc"):
        if not entry.isdecimal():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as stat_file:
                stat = stat_file.read()
        except OSError:
            continue  # It exited after the folder was listed.
        # "pid (name) state ppid ...", where the name can contain spaces and parentheses.
        if int(stat.rpartition(b")")[2].split()[1]) == own_pid:
            children.append(int(entry))
    return children


def _exit_like(exit_code: int) -> NoReturn:
    """Exit with a code from os.waitstatus_to_exitcode, where a negative one is the signal that killed the process."""
    if exit_code < 0:
        signal_number = -exit_code
        # SIGKILL's handler can't be set, and doesn't need to be.
        with suppress(OSError):
            signal.signal(signal_number, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal_number})
        os.kill(os.getpid(), signal_number)
    os._exit(exit_code)
