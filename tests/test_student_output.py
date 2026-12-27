import json
import time
import uuid
from typing import Any

import pytest

from pytest_prairielearn_grader._student_code_runner import student_function_runner
from pytest_prairielearn_grader.utils import FunctionStatusCode

pytest_plugins = ("pytester",)

STUDENT_CODE = """
import time


def train():
    for epoch in range(1000):
        print(f"epoch {epoch}")
        time.sleep(0.05)
"""

TESTS = """
import pytest


@pytest.mark.grading_data(name="shown", points=1)
def test_shown(sandbox):
    sandbox.query_function("train", query_timeout=0.3)


@pytest.mark.grading_data(name="hidden", points=1, include_stdout_feedback=False)
def test_hidden(sandbox):
    sandbox.query_function("train", query_timeout=0.3)
"""


def run_grader(pytester: pytest.Pytester, tests: str, student_code: str) -> dict[str, Any]:
    # A unique module name, since pytester runs in this process and modules stay imported.
    name = f"test_grader_{uuid.uuid4().hex}"
    pytester.path.joinpath(f"{name}.py").write_text(tests)
    pytester.mkdir(name).joinpath("student_code.py").write_text(student_code)
    pytester.runpytest(f"{name}.py")
    return json.loads(pytester.path.joinpath("autograder_results.json").read_text())


def test_output_before_timeout_is_shown(pytester: pytest.Pytester) -> None:
    shown, hidden = run_grader(pytester, TESTS, STUDENT_CODE)["tests"]
    assert "train() timed out after 0.3 seconds." in shown["message"]
    assert "Student code output:\nepoch 0\nepoch 1\n" in shown["message"]
    assert "timed out" in hidden["message"]
    assert "epoch" not in hidden["message"]
    assert shown["points"] == hidden["points"] == 0


def test_result_after_the_deadline_is_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Code that never releases the GIL can finish late, before the runner notices the timeout."""

    class LateFuture:
        def result(self, timeout: float) -> int:
            time.sleep(timeout + 0.05)
            return 1

    class LateExecutor:
        def submit(self, _: object) -> LateFuture:
            return LateFuture()

    monkeypatch.setattr("pytest_prairielearn_grader._student_code_runner.executor", LateExecutor())
    response = student_function_runner({}, "f", 0.01, (), {})
    assert response["status"] == FunctionStatusCode.TIMEOUT
    assert response["value"] is None


STARTUP_TESTS = """
import pytest

pytestmark = pytest.mark.sandbox_timeout(0.5)


@pytest.mark.grading_data(name="shown", points=1)
def test_shown({fixture}):
    pass


@pytest.mark.grading_data(name="hidden", points=1, include_stdout_feedback=False)
def test_hidden({fixture}):
    pass
"""


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        pytest.param("import time; time.sleep(30)", "Student code initialization timed out", id="timeout"),
        pytest.param("raise ValueError('bad loss')", "bad loss", id="exception"),
    ],
)
def test_output_before_startup_failure_is_shown(pytester: pytest.Pytester, failure: str, message: str) -> None:
    results = run_grader(pytester, STARTUP_TESTS.format(fixture="sandbox"), f"print('epoch 0')\n{failure}\n")
    shown, hidden = results["tests"]
    assert message in shown["message"]
    assert "Student code output:\nepoch 0\n" in shown["message"]
    assert message in hidden["message"]
    assert "epoch" not in hidden["message"]


def test_workspace_startup_output_is_shown(pytester: pytest.Pytester) -> None:
    tests = """
import pytest

from pytest_prairielearn_grader import ConfigObject

autograder_config = ConfigObject(workspace_mode=True, workspace_exec_entry="student_code.py", workspace_student_dir=".")


@pytest.mark.grading_data(name="shown", points=1)
def test_shown(workspace_sandbox):
    pass
"""
    (shown,) = run_grader(pytester, tests, "print('epoch 0')\nraise ValueError('bad loss')\n")["tests"]
    assert "bad loss" in shown["message"]
    assert "Student code output:\nepoch 0\n" in shown["message"]


def test_module_sandbox_startup_output_is_shown_once(pytester: pytest.Pytester) -> None:
    tests = STARTUP_TESTS.format(fixture="module_sandbox")
    results = run_grader(pytester, tests, "print('epoch 0')\nraise ValueError('bad loss')\n")
    assert "bad loss" in results["output"]
    assert "Student code output:\nepoch 0\n" in results["output"]
    assert json.dumps(results).count("epoch 0") == 1


def test_module_sandbox_shows_each_tests_own_output(pytester: pytest.Pytester) -> None:
    tests = """
import pytest


@pytest.mark.grading_data(name="first", points=1)
def test_first(module_sandbox):
    module_sandbox.query_function("say", "one")


@pytest.mark.grading_data(name="hidden", points=1, include_stdout_feedback=False)
def test_hidden(module_sandbox):
    module_sandbox.query_function("say", "two")


@pytest.mark.grading_data(name="last", points=1)
def test_last(module_sandbox):
    module_sandbox.query_function("say", "three")
    assert module_sandbox.get_accumulated_stdout() == "loading\\none\\ntwo\\nthree\\n"


@pytest.mark.grading_data(name="silent", points=1)
def test_silent(module_sandbox):
    pass
"""
    results = run_grader(pytester, tests, "print('loading')\n\n\ndef say(text):\n    print(text)\n")
    messages = [test["message"] for test in results["tests"]]
    assert messages == ["Student code output:\nloading\none\n", "", "Student code output:\nthree\n", ""]
    assert results["score"] == 1
