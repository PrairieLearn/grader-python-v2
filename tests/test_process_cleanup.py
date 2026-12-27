"""
Processes that student code leaves behind are stopped with its sandbox.

As root in the grader's Docker image, these run the sandbox as the ag user, like run.sh does.
"""

import sys

import pytest

if sys.platform == "win32":
    pytest.skip("These tests use Unix processes and signals", allow_module_level=True)

import os
import pwd
import time
from collections.abc import Callable
from collections.abc import Iterator
from pathlib import Path

from pytest_prairielearn_grader import fixture as fixture_module
from pytest_prairielearn_grader.fixture import StudentFiles
from pytest_prairielearn_grader.fixture import StudentFixture
from pytest_prairielearn_grader.utils import ProcessStatusCode

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Descendants are only tracked on Linux")

STUDENT_CODE = """
import ctypes
import os
import signal
import subprocess
import sys
import time


def uid():
    return os.getuid()


def start_sleep(new_session):
    return subprocess.Popen(["sleep", "60"], start_new_session=new_session).pid


def start_sleep_ignoring_sigterm():
    process = subprocess.Popen(["sh", "-c", "trap '' TERM; echo ready; exec sleep 60"], stdout=subprocess.PIPE, start_new_session=True)
    process.stdout.readline()
    return process.pid


def start_double_forked_sleep():
    # The shell exits right away, so the sleep has no parent in the sandbox.
    command = "sleep 60 >/dev/null 2>&1 & echo $!"
    return int(subprocess.run(["sh", "-c", command], start_new_session=True, capture_output=True).stdout)


def fork_sleep():
    # Unlike a subprocess, this inherits the sandbox's end of the pipe to the grader.
    pid = os.fork()
    if pid == 0:
        os.setsid()
        time.sleep(60)
        os._exit(0)
    return pid


def start_fork_chain(path):
    # Each process is replaced by its child, so there's always a new one to stop. It ends by itself.
    code = '''
import os, sys, time
end = time.monotonic() + 20
while time.monotonic() < end:
    if os.fork():
        os._exit(0)
    os.setsid()
    with open(sys.argv[1], "a") as f:
        f.write(".")
'''
    subprocess.Popen([sys.executable, "-c", code, path], start_new_session=True)
    time.sleep(0.3)


def ignore_sigterm():
    # signal.signal only works on the main thread, and student code runs on another one.
    libc = ctypes.CDLL(None)
    libc.signal.argtypes = [ctypes.c_int, ctypes.c_void_p]
    libc.signal(signal.SIGTERM, 1)


def stop(new_session):
    pid = start_sleep(new_session)
    print(pid, file=open(os.environ["PID_FILE"], "w"), flush=True)
    os._exit(3)
"""


def _worker_username() -> str | None:
    if os.geteuid() != 0:
        return None
    try:
        pwd.getpwnam("ag")
    except KeyError:
        return None
    return "ag"


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def start_sandbox(tmp_path: Path) -> Iterator[Callable[[], StudentFixture]]:
    sandboxes = []
    student_code_file = tmp_path / "student_code.py"
    student_code_file.write_text(STUDENT_CODE)
    missing = tmp_path / "missing.py"

    def start() -> StudentFixture:
        sandbox = StudentFixture(
            file_names=StudentFiles(missing, missing, student_code_file, missing),
            import_whitelist=None,
            import_blacklist=None,
            starting_vars=None,
            builtin_whitelist=["open"],
            names_for_user_list=None,
            worker_username=_worker_username(),
        )
        sandboxes.append(sandbox)
        response = sandbox.start_student_code_server(initialization_timeout=10)
        assert response["status"] == ProcessStatusCode.SUCCESS, response
        return sandbox

    yield start
    for sandbox in sandboxes:
        sandbox._cleanup()


def test_sandbox_drops_privileges(start_sandbox: Callable[[], StudentFixture]) -> None:
    username = _worker_username()
    expected_uid = os.getuid() if username is None else pwd.getpwnam(username).pw_uid
    assert start_sandbox().query_function("uid") == expected_uid


@linux_only
@pytest.mark.parametrize(
    ("function_name", "args"),
    [
        pytest.param("start_sleep", (False,), id="same_session"),
        pytest.param("start_sleep", (True,), id="new_session"),
        pytest.param("start_sleep_ignoring_sigterm", (), id="ignores_sigterm"),
        pytest.param("start_double_forked_sleep", (), id="double_fork"),
        pytest.param("fork_sleep", (), id="fork"),
    ],
)
def test_cleanup_stops_leftover_process(start_sandbox: Callable[[], StudentFixture], function_name: str, args: tuple[object, ...]) -> None:
    sandbox = start_sandbox()
    pid = sandbox.query_function(function_name, *args, query_timeout=10)
    assert _is_running(pid)

    sandbox._cleanup()

    assert not _is_running(pid)


@linux_only
def test_cleanup_stops_process_that_keeps_forking(start_sandbox: Callable[[], StudentFixture]) -> None:
    sandbox = start_sandbox()
    # In a folder the sandbox's user can write to; pytest's tmp_path is private to the grader's user.
    path = Path(f"/tmp/fork_chain_{os.getpid()}")  # noqa: S108
    path.touch()
    path.chmod(0o666)
    try:
        sandbox.query_function("start_fork_chain", str(path), query_timeout=10)
        assert path.stat().st_size > 0

        sandbox._cleanup()

        size = path.stat().st_size
        time.sleep(0.3)
        assert path.stat().st_size == size
    finally:
        path.unlink()


@linux_only
def test_cleanup_leaves_other_sandboxes_running(start_sandbox: Callable[[], StudentFixture]) -> None:
    """A module_sandbox stays in use while the sandboxes of single tests come and go."""
    module_sandbox = start_sandbox()
    module_pid = module_sandbox.query_function("start_sleep", True)
    sandbox = start_sandbox()
    pid = sandbox.query_function("start_sleep", True)

    sandbox._cleanup()

    assert not _is_running(pid)
    assert _is_running(module_pid)
    assert module_sandbox.query_function("uid") is not None

    module_sandbox._cleanup()

    assert not _is_running(module_pid)


@linux_only
def test_leftover_process_is_stopped_when_sandbox_exits(
    start_sandbox: Callable[[], StudentFixture], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = Path(f"/tmp/leftover_pid_{os.getpid()}")  # noqa: S108
    path.touch()
    path.chmod(0o666)
    monkeypatch.setenv("PID_FILE", str(path))
    try:
        sandbox = start_sandbox()
        # The supervisor passes on the sandbox's exit code, after stopping what it left running.
        with pytest.raises(RuntimeError, match="exit code 3"):
            sandbox.query_function("stop", True, query_timeout=10)
        pid = int(path.read_text())
    finally:
        path.unlink()

    assert not _is_running(pid)


def test_cleanup_is_bounded_when_sandbox_ignores_sigterm(
    start_sandbox: Callable[[], StudentFixture], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fixture_module, "CLEANUP_TIMEOUT", 1.0)
    sandbox = start_sandbox()
    sandbox.query_function("ignore_sigterm")
    process = sandbox.process
    assert process is not None
    assert process.pid is not None

    start = time.monotonic()
    sandbox._cleanup()

    assert time.monotonic() - start < 3
    assert not _is_running(process.pid)
