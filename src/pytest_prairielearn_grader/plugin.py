import json
import logging
import math
import os
import sys
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any
from typing import Literal
from typing import NamedTuple
from typing import cast

import _pytest
import _pytest.reports
import _pytest.terminal
import pytest
from _pytest.config import Config
from _pytest.outcomes import Failed
from prettytable import PrettyTable

from .config import ConfigObject
from .fixture import FeedbackFixture
from .fixture import SandboxStopped
from .fixture import StudentFiles
from .fixture import StudentFixture
from .fixture import WorkspaceFixture
from .utils import GradingOutputLevel
from .utils import ProcessStartResponse
from .utils import ProcessStatusCode
from .utils import get_output_level_marker

logger = logging.getLogger(__name__)

# Default configuration constants
DEFAULT_SANDBOX_TIMEOUT = 1.0
DEFAULT_IMPORT_BLACKLIST = ["os", "sys", "subprocess", "pathlib", "shutil"]
# A grader image can raise the default sandbox timeout through this environment variable. Per-question
# configuration always overrides it, so questions can still set a lower (or higher) value.
ENV_DEFAULT_SANDBOX_TIMEOUT = "PL_GRADER_SANDBOX_TIMEOUT"


def _default_sandbox_timeout() -> float:
    """The sandbox timeout used when a question doesn't set one.

    Reads ``PL_GRADER_SANDBOX_TIMEOUT`` so an image (such as the torch image, where importing the
    framework and running a model easily exceeds a second) can bake in a more sensible default.
    Falls back to ``DEFAULT_SANDBOX_TIMEOUT`` when the variable is unset or invalid.
    """
    raw = os.environ.get(ENV_DEFAULT_SANDBOX_TIMEOUT)
    if raw is None:
        return DEFAULT_SANDBOX_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Ignoring invalid %s=%r; using %s", ENV_DEFAULT_SANDBOX_TIMEOUT, raw, DEFAULT_SANDBOX_TIMEOUT)
        return DEFAULT_SANDBOX_TIMEOUT
    if value <= 0:
        logger.warning("Ignoring non-positive %s=%r; using %s", ENV_DEFAULT_SANDBOX_TIMEOUT, raw, DEFAULT_SANDBOX_TIMEOUT)
        return DEFAULT_SANDBOX_TIMEOUT
    return value


# Failing subtests shown in a test's message. The rest are only counted, to keep the message readable.
MAX_SHOWN_SUBTEST_FAILURES = 5


class SandboxStartupFailed(Failed):
    """
    Raised when the student code sandbox fails to start (an exception, timeout or no response
    while running student code at startup).

    The message is already formatted for the test's output level, so the result collector
    shows it to the student as it is instead of wrapping it in another exception header.
    """

    # What the code printed before the startup failed.
    stdout: str = ""

    def __init__(self, msg: str | None = None, pytrace: bool = False) -> None:
        super().__init__(msg, pytrace)


class SyntaxBlockedTest(SandboxStartupFailed):
    """A startup failure already explained in the submission-level feedback."""


class ModuleInitError(NamedTuple):
    """Why a module sandbox failed to start, shown once for all the tests that use it."""

    message: str
    ungradable_syntax: bool
    stdout: str


class TestResult(NamedTuple):
    """Container for test execution results."""

    report: _pytest.reports.TestReport
    call: pytest.CallInfo
    stdout: str


@dataclass(frozen=True, slots=True)
class SubtestResult:
    """The result of one `subtests.test()` block in a test."""

    label: str | None
    outcome: str
    excinfo: pytest.ExceptionInfo[BaseException] | None
    # The `weight` keyword argument. Newer pytest versions keep its repr, such as "2", instead.
    weight: object = None


def get_subtest_weights(subtests: list[SubtestResult]) -> list[float]:
    """
    Each subtest's weight from `subtests.test(weight=...)`, or 1 without one. Raises ValueError,
    with a message for the instructor, if a weight isn't a non-negative number or they're all 0.
    """
    weights = []
    for subtest in subtests:
        if subtest.weight is None:
            weights.append(1.0)
            continue
        weight = math.nan
        if isinstance(subtest.weight, int | float | str) and not isinstance(subtest.weight, bool):
            try:
                weight = float(subtest.weight)
            except ValueError:
                pass
        if not math.isfinite(weight) or weight < 0:
            raise ValueError(f"A subtest's weight must be a non-negative int or float, not {subtest.weight}.")
        weights.append(weight)
    if sum(weights) == 0:
        raise ValueError("At least one subtest needs a weight greater than 0.")
    return weights


def format_failure(
    excinfo: pytest.ExceptionInfo[BaseException], output_level: GradingOutputLevel, when: Literal["setup", "call", "teardown"]
) -> str:
    """Format the exception that failed a test, or one of its subtests, for the test's output level."""
    if isinstance(excinfo.value, SandboxStartupFailed):
        # The sandbox startup handler already formatted this message for the
        # output level, so show it in full without another exception header.
        return str(excinfo.value)

    if output_level == GradingOutputLevel.Friendly:
        # Friendly mode: show only the exception message text with
        # no exception class name, traceback, or "failed with" prefix.
        return str(excinfo.value)

    # Customize the message based on the failure phase
    if when == "setup":
        phase_message = "Student code execution failed with an exception"
    elif when == "teardown":
        phase_message = "Student code teardown failed with an exception"
    else:
        phase_message = "Student code grading failed with an exception"

    if output_level == GradingOutputLevel.ExceptionName:
        return f"{phase_message}: {excinfo.type.__name__}"

    if output_level == GradingOutputLevel.ExceptionMessage:
        # TODO make this work with multiline messages somehow?
        exception_message = str(excinfo.value).split(os.linesep)[0]
        return f"{phase_message}: {excinfo.type.__name__}{os.linesep}Exception Message: {exception_message}"

    # If showing more than the exception name, show the message + full traceback
    return str(excinfo.getrepr(style="no"))


def format_subtest_results(subtests: list[SubtestResult], output_level: GradingOutputLevel) -> str:
    """
    Summarize a test's subtests: how many passed, the first few failures, and the checks that
    didn't run because the sandbox stopped after a timeout.
    """
    passed = sum(subtest.outcome == "passed" for subtest in subtests)
    blocks = [f"{passed}/{len(subtests)} checks passed."]

    stopped: list[SandboxStopped] = []
    shown: list[SubtestResult] = []
    for subtest in subtests:
        if subtest.excinfo is not None and isinstance(subtest.excinfo.value, SandboxStopped):
            stopped.append(subtest.excinfo.value)
        elif subtest.outcome != "passed":
            shown.append(subtest)

    for subtest in shown[:MAX_SHOWN_SUBTEST_FAILURES]:
        message = format_failure(subtest.excinfo, output_level, "call") if subtest.excinfo is not None else subtest.outcome
        if subtest.label is None:
            blocks.append(message)
        elif "\n" in message:
            blocks.append(f"{subtest.label}:{os.linesep}{message}")
        else:
            blocks.append(f"{subtest.label}: {message}")

    if len(shown) > MAX_SHOWN_SUBTEST_FAILURES:
        hidden = len(shown) - MAX_SHOWN_SUBTEST_FAILURES
        blocks.append(f"...and {hidden} more {'check' if hidden == 1 else 'checks'} failed.")

    if stopped:
        remaining = "The remaining check" if len(stopped) == 1 else f"The remaining {len(stopped)} checks"
        blocks.append(f"{remaining} didn't run because {stopped[0].timed_out_call}.")

    return (os.linesep * 2).join(blocks)


def get_tests_dir(test_module: ModuleType) -> Path | None:
    """
    Get the tests folder for a test module: the folder named after the module, next to it.

    For /grade/run/test_student.py that's /grade/run/test_student/, which holds the question's
    tests files (leading_code.py, helper modules, data files) and the student/ folder.
    The tests_dir fixture exposes this to tests.
    """

    if test_module is None:
        # In case the test is not in a module (e.g., it is a class method)
        # or a standalone function, you can skip this step
        return None

    # Access the __file__ attribute of the module
    module_filepath_str = test_module.__file__

    if module_filepath_str is None:
        return None

    # Convert it to a pathlib.Path object for easier manipulation
    module_path = Path(module_filepath_str)

    return module_path.parent / module_path.stem


def _find_data_json(request: pytest.FixtureRequest) -> Path | None:
    """Prefer the file named by --data-json-path, and otherwise use data.json next to the test file."""
    data_json_path = request.config.getoption("--data-json-path")
    if data_json_path is not None and Path(data_json_path).is_file():
        return Path(data_json_path)

    tests_dir = get_tests_dir(request.module)
    return None if tests_dir is None else tests_dir / "data.json"


@pytest.fixture(scope="module")
def data_json(request: pytest.FixtureRequest) -> dict[str, Any] | None:
    try:
        data_file = _find_data_json(request)
        if data_file is None:
            logger.debug("No location to load data.json from")
            return None
        logger.debug(f"Loading data.json from {data_file}")
        return json.loads(data_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.debug("No data.json found")
        return None
    except (OSError, ValueError) as e:
        raise RuntimeError(f"Could not load data.json: {e}") from e

    # if tests_dir is None or not tests_dir.is_dir():
    #     raise ValueError(f"Tests folder '{tests_dir}' not found or is not a directory.")

    # if not data_file.is_file():
    #     raise ValueError(f"Data file '{data_file.name}' not found in '{tests_dir}'.")


def _load_helper_modules(
    request: pytest.FixtureRequest,
    names: list[str] | None,
    import_blacklist: list[str] | None,
) -> dict[str, str] | None:
    """
    Read the source of each module named by the helper_modules setting.

    A problem with these files is the instructor's to fix, so it makes the submission ungradable
    instead of costing the student an attempt.
    """
    if names is None:
        return None

    tests_dir = get_tests_dir(request.module)
    sources: dict[str, str] = {}
    for name in names:
        path = None if tests_dir is None else tests_dir / f"{name}.py"
        try:
            if import_blacklist is not None and name in import_blacklist:
                raise ValueError("it's also in import_blacklist, so it can't be imported")
            if path is None or not path.is_file():
                raise FileNotFoundError(f"{path} doesn't exist")
            sources[name] = path.read_text(encoding="utf-8")
            compile(sources[name], f"{name}.py", "exec")
        except (OSError, ValueError, SyntaxError) as e:
            message = f"Autograder configuration error in helper_modules: can't use '{name}': {e}"
            request.config.result_collector_plugin.collection_errors.append(message)  # type: ignore[attr-defined]
            raise SandboxStartupFailed(message) from e
    return sources


def _resolve_data_files(request: pytest.FixtureRequest, names: list[str] | None) -> dict[str, Path] | None:
    """
    Find each file named by the data_files setting in the tests folder.

    A missing file is the instructor's to fix, so it makes the submission ungradable instead of
    costing the student an attempt.
    """
    if names is None:
        return None

    tests_dir = get_tests_dir(request.module)
    paths: dict[str, Path] = {}
    for name in names:
        path = None if tests_dir is None else tests_dir / name
        if path is None or not path.is_file():
            message = f"Autograder configuration error in data_files: can't use '{name}': {path} doesn't exist"
            request.config.result_collector_plugin.collection_errors.append(message)  # type: ignore[attr-defined]
            raise SandboxStartupFailed(message)
        paths[name] = path
    return paths


@pytest.fixture(scope="module")
def tests_dir(request: pytest.FixtureRequest) -> Path:
    """
    The question's tests folder, which holds leading_code.py, helper modules and data files.

    Tests can read instructor files from it, for example to compute expected values from the
    same data file that data_files gives the student: ``np.loadtxt(tests_dir / "data.txt")``.
    """
    path = get_tests_dir(request.module)
    if path is None:
        pytest.fail("tests_dir: the test module has no file, so its tests folder can't be found", pytrace=False)
    return path


@dataclass(frozen=True, slots=True)
class _ResolvedSandboxConfig:
    """The configuration shared by the student and workspace fixtures, resolved once per fixture."""

    initialization_timeout: float
    import_whitelist: list[str] | None
    import_blacklist: list[str] | None
    builtin_whitelist: list[str] | None
    starting_vars: dict[str, Any]
    names_for_user_list: list[str] | None
    helper_module_names: list[str] | None
    data_file_names: list[str] | None
    # The module-level ConfigObject, kept so each fixture can read its own extra fields
    # (notebook_cell_tag for the student fixture, workspace_exec_entry for the workspace one).
    config_object: ConfigObject | None


def _resolve_sandbox_config(
    request: pytest.FixtureRequest,
    data_json: dict[str, Any] | None,
) -> _ResolvedSandboxConfig:
    """
    Resolve the configuration common to the sandbox, module_sandbox and workspace_sandbox fixtures.

    Reads params from data.json and the module-level ConfigObject (or module-level timeout/mark
    when there's no ConfigObject), merges them with the ConfigObject taking precedence, and injects
    the names_for_user values into starting_vars.
    """
    initialization_timeout: float = _default_sandbox_timeout()

    if data_json is None:
        params_dict = {}
        logger.debug("No data.json provided, using empty params")
    else:
        params_dict = data_json.get("params", {})
        logger.debug(f"Loaded params from data.json: {list(params_dict.keys())}")

    # Check for module-level ConfigObject that overrides all other configuration
    config_dict: dict[str, Any] = {}
    config_object: ConfigObject | None = None
    helper_module_names: list[str] | None = None
    data_file_names: list[str] | None = None
    if hasattr(request, "module") and hasattr(request.module, "autograder_config"):
        config_object = request.module.autograder_config
        if not isinstance(config_object, ConfigObject):
            pytest.fail(f"autograder_config must be a ConfigObject instance, got {type(config_object).__name__}")
        logger.debug("Using module-level autograder_config - overriding all other configuration sources")
        config_dict = config_object.to_dict()
        # Handle timeout and starting_vars separately as they're not in to_dict().
        # A None timeout means "use the image/global default" computed above.
        if config_object.sandbox_timeout is not None:
            initialization_timeout = config_object.sandbox_timeout
        config_starting_vars = config_object.starting_vars
        helper_module_names = config_object.helper_modules
        data_file_names = config_object.data_files
    else:
        # Check for module-level timeout variable (works for module-scoped fixtures)
        # This allows setting: sandbox_timeout = 0.5 at module level
        if hasattr(request, "module") and hasattr(request.module, "sandbox_timeout"):
            initialization_timeout = request.module.sandbox_timeout
            logger.debug(f"Using module-level timeout: {initialization_timeout}s")

        # Check for the custom mark (overrides module-level setting)
        marker = request.node.get_closest_marker("sandbox_timeout")
        if marker and marker.args:
            initialization_timeout = marker.args[0]
            logger.debug(f"Using test-specific timeout override: {initialization_timeout}s")

        config_starting_vars = {}

    # Handle names_for_user before merging - ConfigObject has list[str], data.json has list[dict]
    names_for_user_list: list[str] | None = None
    if "names_for_user" in config_dict:
        # ConfigObject format: already list of strings
        names_for_user_list = config_dict["names_for_user"]
    elif "names_for_user" in params_dict:
        # data.json format: extract names from list of dicts
        names_for_user_list = [item["name"] for item in params_dict["names_for_user"]]

    # Merge config_dict with params_dict, with config_dict taking precedence
    merged_params = {**params_dict, **config_dict}

    import_whitelist = merged_params.get("import_whitelist")
    # Default blacklist for security - blocks dangerous system operations
    import_blacklist = merged_params.get("import_blacklist", DEFAULT_IMPORT_BLACKLIST)
    # TODO make sure this contains only valid builtins
    builtin_whitelist = merged_params.get("builtin_whitelist")

    logger.debug(f"Import restrictions - whitelist: {import_whitelist}, blacklist: {import_blacklist}")

    # Merge starting_vars: __data_params always present, then config_starting_vars
    starting_vars: dict[str, Any] = {
        "__data_params": deepcopy(params_dict) if data_json is not None else {},
        **config_starting_vars,
    }

    # Process names_for_user_list to inject variables from params_dict or starting_vars
    if names_for_user_list is not None:
        for name in names_for_user_list:
            # Check if value is already in starting_vars (from ConfigObject), otherwise get from params
            if name in starting_vars and name != "__data_params":
                value = starting_vars[name]
            else:
                value = params_dict.get(name, None)

            starting_vars[name] = value

    return _ResolvedSandboxConfig(
        initialization_timeout=initialization_timeout,
        import_whitelist=import_whitelist,
        import_blacklist=import_blacklist,
        builtin_whitelist=builtin_whitelist,
        starting_vars=starting_vars,
        names_for_user_list=names_for_user_list,
        helper_module_names=helper_module_names,
        data_file_names=data_file_names,
        config_object=config_object,
    )


def _initialize_sandbox_fixture(
    request: pytest.FixtureRequest,
    data_json: dict[str, Any] | None,
    file_names: StudentFiles,
) -> tuple[StudentFixture, float]:
    """
    Common initialization logic for both sandbox and module_sandbox fixtures.
    Returns the StudentFixture and the initialization timeout.
    """
    config = _resolve_sandbox_config(request, data_json)
    notebook_cell_tag = config.config_object.notebook_cell_tag if config.config_object is not None else None

    fixture = StudentFixture(
        file_names=file_names,
        import_whitelist=config.import_whitelist,
        import_blacklist=config.import_blacklist,
        starting_vars=config.starting_vars,
        builtin_whitelist=config.builtin_whitelist,
        names_for_user_list=config.names_for_user_list,
        worker_username=request.config.getoption("--worker-username"),
        notebook_cell_tag=notebook_cell_tag,
        helper_modules=_load_helper_modules(request, config.helper_module_names, config.import_blacklist),
        data_files=_resolve_data_files(request, config.data_file_names),
    )

    return fixture, config.initialization_timeout


def _get_config_output_level(module: ModuleType | None) -> str | None:
    """Get the output_level from module-level config (ConfigObject or variable)."""
    if module is None:
        return None
    if hasattr(module, "autograder_config"):
        config_obj = module.autograder_config
        if isinstance(config_obj, ConfigObject):
            return config_obj.output_level
    elif hasattr(module, "output_level"):
        return str(module.output_level)
    return None


def _handle_sandbox_startup_errors(
    request: pytest.FixtureRequest,
    response: ProcessStartResponse,
    initialization_timeout: float,
) -> None:
    """
    Common error handling logic for sandbox fixture startup failures.
    Handles exceptions, timeouts, and other error conditions.

    When a SyntaxError is detected and `syntax_errors_ungradable` is enabled,
    the error is recorded as a format error, making the submission ungradable
    (student does not lose an attempt).
    """
    response_status = response["status"]

    if response_status == ProcessStatusCode.EXCEPTION:
        config_level = _get_config_output_level(request.module)
        output_level: GradingOutputLevel = get_output_level_marker(request.node.get_closest_marker("output"), config_level)

        logger.debug(f"Grading output level set to: {output_level}")
        exception_name = response.get("execution_error", "Unknown error")

        diagnostic = response.get("syntax_diagnostic")
        if diagnostic is not None and (grader_log := diagnostic.get("grader_log")):
            plugin: ResultCollectorPlugin = request.config.result_collector_plugin  # type: ignore[attr-defined]
            if diagnostic.get("ambiguous"):
                if diagnostic["summary"] not in plugin.format_errors:
                    plugin.format_errors.append(diagnostic["summary"])
                logger.warning("Could not attribute compilation failure: %s", grader_log)
            elif grader_log not in plugin.collection_errors:
                plugin.collection_errors.append(grader_log)
                logger.warning("Grader compilation failed: %s", grader_log)
            raise SyntaxBlockedTest(diagnostic["summary"])

        exception_message = response.get("execution_message", "") or ""
        if diagnostic is not None or exception_name == "SyntaxError":
            if _record_syntax_error_as_ungradable(request, response):
                raise SyntaxBlockedTest(exception_message or str(exception_name))

        if output_level == GradingOutputLevel.Friendly:
            detail = diagnostic["detail"] if diagnostic is not None else ""
            raise SandboxStartupFailed(detail or exception_message or str(exception_name))

        fail_message = f"Student code execution failed with an exception: {exception_name}"

        if output_level == GradingOutputLevel.ExceptionName:
            raise SandboxStartupFailed(fail_message)

        fail_message += f"{os.linesep}Exception Message: {exception_message}"

        if output_level == GradingOutputLevel.ExceptionMessage:
            raise SandboxStartupFailed(fail_message)

        assert output_level == GradingOutputLevel.FullTraceback

        if exception_traceback := response.get("execution_traceback", ""):
            fail_message += f"{os.linesep * 2}{exception_traceback}"

        raise SandboxStartupFailed(fail_message)

    elif response_status == ProcessStatusCode.TIMEOUT:
        raise SandboxStartupFailed("Student code initialization timed out")

    elif response_status == ProcessStatusCode.NO_RESPONSE:
        raise SandboxStartupFailed(f"No response from initialization with timeout {initialization_timeout}")

    elif response_status != ProcessStatusCode.SUCCESS:
        logger.warning(f"Unexpected status in response from student code server: {response}")
        pytest.fail(f"Unexpected status from student code server: {response_status}", pytrace=False)


def _check_sandbox_startup(
    request: pytest.FixtureRequest,
    response: ProcessStartResponse,
    initialization_timeout: float,
) -> None:
    """Raise an error, including anything the code printed, if the sandbox failed to start."""
    try:
        _handle_sandbox_startup_errors(request, response, initialization_timeout)
    except SandboxStartupFailed as e:
        e.stdout = response["stdout"]
        raise


def _record_syntax_error_as_ungradable(
    request: pytest.FixtureRequest,
    response: ProcessStartResponse,
) -> bool:
    """
    Record a SyntaxError as a format error if `syntax_errors_ungradable` is enabled.
    This makes the submission ungradable so the student doesn't lose an attempt.
    """
    # Check if syntax_errors_ungradable is enabled (default: True)
    syntax_errors_ungradable = True
    test_module = request.module
    if hasattr(test_module, "autograder_config"):
        config_obj = test_module.autograder_config
        if isinstance(config_obj, ConfigObject):
            syntax_errors_ungradable = config_obj.syntax_errors_ungradable
    elif hasattr(test_module, "syntax_errors_ungradable"):
        syntax_errors_ungradable = bool(test_module.syntax_errors_ungradable)

    if not syntax_errors_ungradable:
        return False

    plugin: ResultCollectorPlugin = request.config.result_collector_plugin  # type: ignore[attr-defined]
    diagnostic = response.get("syntax_diagnostic")
    if diagnostic is not None:
        error_msg = diagnostic["summary"]
        if diagnostic["detail"] and diagnostic["detail"] != error_msg:
            plugin.syntax_error_details[error_msg] = diagnostic["detail"]
    else:
        exception_message = response.get("execution_message", "") or "Unknown syntax error"
        error_msg = f"SyntaxError: {exception_message}"
    if error_msg not in plugin.format_errors:
        plugin.format_errors.append(error_msg)
        logger.info(f"Recorded format error (submission will be marked ungradable): {error_msg}")
    return True


def _start_and_yield_sandbox(
    request: pytest.FixtureRequest,
    fixture: StudentFixture,
    initialization_timeout: float,
) -> Iterable[StudentFixture]:
    """
    Common logic to start a sandbox server and yield the fixture.
    Handles cleanup in the finally block.
    """
    try:
        # TODO also get this configuration by reading from the marker
        logger.debug(f"Starting sandbox for {request.node.nodeid} with timeout {initialization_timeout}s")
        response = fixture.start_student_code_server(initialization_timeout=initialization_timeout)
        _check_sandbox_startup(request, response, initialization_timeout)
        logger.debug(f"Sandbox started successfully for {request.node.nodeid}")

        yield fixture
    finally:
        logger.debug(f"Cleaning up sandbox for {request.node.nodeid}")
        fixture._cleanup()


@pytest.fixture
def sandbox(request: pytest.FixtureRequest, data_json: dict[str, Any] | None) -> Iterable[StudentFixture]:
    if hasattr(request, "module") and hasattr(request.module, "autograder_config"):
        config = request.module.autograder_config
        if isinstance(config, ConfigObject) and config.workspace_mode:
            pytest.fail(
                "sandbox fixture cannot be used with workspace_mode=True. "
                "Replace 'sandbox' with 'workspace_sandbox' in your test, "
                "or set workspace_mode=False in your ConfigObject.",
                pytrace=False,
            )

    # Get student files from parameterization or find them
    if hasattr(request, "param"):
        # Parameterized case - multiple student files
        student_files = request.param
    else:
        # Non-parameterized case - need to find student files
        file_tups = _find_student_files(request.module)
        if not file_tups:
            pytest.fail("No student code files found")
        if len(file_tups) > 1:
            pytest.fail(
                f"Multiple student code files found: {[f.student_code_file.name for f in file_tups]}. "
                f"Use pytest_generate_tests to parameterize or set student_code_pattern in ConfigObject."
            )
        student_files = file_tups[0]

    fixture, initialization_timeout = _initialize_sandbox_fixture(request, data_json, student_files)
    yield from _start_and_yield_sandbox(request, fixture, initialization_timeout)


def _find_student_files(module: ModuleType) -> list[StudentFiles]:
    """
    Find all student code files for a module and return StudentFiles objects.
    Returns empty list if no tests folder or no matching files found.
    """
    tests_dir = get_tests_dir(module)
    if tests_dir is None or not tests_dir.is_dir():
        return []

    # Check for ConfigObject first, then module-level pattern, then default
    if hasattr(module, "autograder_config") and isinstance(module.autograder_config, ConfigObject):
        student_code_pattern = module.autograder_config.student_code_pattern
    else:
        student_code_pattern = getattr(module, "student_code_pattern", "student_code*.py")
    logger.debug(f"Looking for student code files in {tests_dir} with pattern '{student_code_pattern}'")

    # Set up file paths
    leading_file = tests_dir / "leading_code.py"
    trailing_file = tests_dir / "trailing_code.py"
    setup_code_file = tests_dir / "setup_code.py"

    student_code_files = list(tests_dir.glob(student_code_pattern))
    # Fall back to student/ subdirectory — matches the production Docker layout where
    # run.sh moves /grade/student → test_student/student/ as a whole directory.
    if not student_code_files:
        student_subdir = tests_dir / "student"
        if student_subdir.is_dir():
            student_code_files = list(student_subdir.glob(student_code_pattern))
    logger.debug(f"Found {len(student_code_files)} student code file(s): {[f.name for f in student_code_files]}")

    return [StudentFiles(leading_file, trailing_file, student_code_file, setup_code_file) for student_code_file in student_code_files]


def _find_workspace_dir(module: ModuleType) -> Path | None:
    """
    Resolve the workspace student directory for a test module.

    Resolution order:
    1. ``autograder_config.workspace_student_dir`` if set as an absolute path.
    2. ``autograder_config.workspace_student_dir`` resolved relative to the
       module's tests folder (``<parent>/<stem>/``). if set as a relative path.
    3. A sub-directory named ``"student"`` inside the module's tests folder
       (mirrors the ``/grade/student`` directory provided by PrairieLearn and
       the layout created by the pytester-based test runner).
    4. A sub-directory named ``"student"`` in the same directory as the test
       file itself (natural layout when running a test file directly).
    """
    config_workspace_dir: str | None = None
    if hasattr(module, "autograder_config") and isinstance(module.autograder_config, ConfigObject):
        config_workspace_dir = module.autograder_config.workspace_student_dir

    if config_workspace_dir is not None:
        p = Path(config_workspace_dir)
        if p.is_absolute():
            return p if p.is_dir() else None
        # Relative path: try resolving from tests_dir first, then module parent
        tests_dir = get_tests_dir(module)
        if tests_dir is not None:
            resolved = tests_dir / p
            if resolved.is_dir():
                return resolved
        module_file = getattr(module, "__file__", None)
        if module_file is not None:
            resolved = Path(module_file).parent / p
            if resolved.is_dir():
                return resolved
        return None

    # Default: look for a 'student' sub-directory.
    # Check the data subdir first (matches the pytester layout used by the automated
    # scenario runner), then fall back to the module's own parent directory (the
    # natural layout when running a test file directly from its source location).
    tests_dir = get_tests_dir(module)
    if tests_dir is not None and tests_dir.is_dir():
        candidate = tests_dir / "student"
        if candidate.is_dir():
            return candidate

    module_file = getattr(module, "__file__", None)
    if module_file is not None:
        candidate = Path(module_file).parent / "student"
        if candidate.is_dir():
            return candidate

    return None


def _initialize_workspace_fixture(
    request: pytest.FixtureRequest,
    data_json: dict[str, Any] | None,
    workspace_dir: Path,
) -> tuple[WorkspaceFixture, float]:
    """Initialise a WorkspaceFixture analogously to _initialize_sandbox_fixture."""
    config = _resolve_sandbox_config(request, data_json)
    exec_entry = config.config_object.workspace_exec_entry if config.config_object is not None else None

    # Resolve setup_code_file from the test module's tests folder
    tests_dir = get_tests_dir(request.module)
    setup_code_file = (tests_dir / "setup_code.py") if tests_dir is not None else Path("setup_code.py")

    fixture = WorkspaceFixture(
        workspace_dir=workspace_dir,
        setup_code_file=setup_code_file,
        import_whitelist=config.import_whitelist,
        import_blacklist=config.import_blacklist,
        starting_vars=config.starting_vars,
        builtin_whitelist=config.builtin_whitelist,
        names_for_user_list=config.names_for_user_list,
        worker_username=request.config.getoption("--worker-username"),
        exec_entry=exec_entry,
        helper_modules=_load_helper_modules(request, config.helper_module_names, config.import_blacklist),
        data_files=_resolve_data_files(request, config.data_file_names),
    )
    return fixture, config.initialization_timeout


@pytest.fixture
def workspace_sandbox(request: pytest.FixtureRequest, data_json: dict[str, Any] | None) -> Iterable[WorkspaceFixture]:
    """
    Function-scoped fixture for grading workspace-based student projects.

    Usage in a test file::

        from pytest_prairielearn_grader import ConfigObject
        from pytest_prairielearn_grader.fixture import WorkspaceFixture

        autograder_config = ConfigObject(workspace_mode=True, sandbox_timeout=5.0)

        @pytest.mark.grading_data(name="Add two numbers", points=5)
        def test_add(workspace_sandbox: WorkspaceFixture):
            result = workspace_sandbox.query_function("calculator.add", 2, 3)
            assert result == 5

    By default the fixture looks for a ``student/`` sub-directory next to the test
    file.  Override the path via ``ConfigObject(workspace_student_dir="/grade/student")``
    for PrairieLearn deployment.
    """
    if hasattr(request, "module") and hasattr(request.module, "autograder_config"):
        config = request.module.autograder_config
        if isinstance(config, ConfigObject) and not config.workspace_mode:
            pytest.fail(
                "workspace_sandbox fixture requires workspace_mode=True in your ConfigObject. "
                "Set workspace_mode=True or replace 'workspace_sandbox' with 'sandbox'.",
                pytrace=False,
            )

    workspace_dir = _find_workspace_dir(request.module)
    if workspace_dir is None:
        pytest.fail(
            "workspace_sandbox: could not find the student workspace directory. "
            "Create a 'student/' sub-directory next to your test file, or set "
            "workspace_student_dir in your ConfigObject."
        )

    fixture, initialization_timeout = _initialize_workspace_fixture(request, data_json, workspace_dir)

    try:
        response = fixture.start_workspace_server(initialization_timeout=initialization_timeout)
        _check_sandbox_startup(request, response, initialization_timeout)
        yield fixture
    finally:
        fixture._cleanup()


def _get_student_files_from_request(request: pytest.FixtureRequest) -> StudentFiles:
    """
    Get StudentFiles either from parameterization or by finding the single file manually.
    This handles both parameterized and non-parameterized cases consistently.
    """
    if hasattr(request, "param"):
        # Parameterized case - multiple student files
        logger.debug(f"Using parameterized student file: {request.param.student_code_file}")
        return request.param
    else:
        # Non-parameterized case - single student file, need to find it manually
        logger.debug("No parameterization found, looking for single student code file")
        student_files_list = _find_student_files(request.module)

        if not student_files_list:
            pytest.fail("No student code files found for module sandbox")

        if len(student_files_list) > 1:
            pytest.fail(
                f"Multiple student code files found: {[f.student_code_file.name for f in student_files_list]}. "
                f"This should have been parameterized. Please check pytest_generate_tests."
            )

        return student_files_list[0]


@pytest.fixture
def module_sandbox(request: pytest.FixtureRequest, data_json: dict[str, Any] | None) -> Iterable[StudentFixture]:
    """
    Module-scoped sandbox fixture that shares the same student code server across all tests in a module.
    This fixture automatically handles both single and multiple student code files:
    - Single file: State persists across all tests in the module
    - Multiple files: Each file gets its own cached sandbox with independent state

    This fixture combines the benefits of:
    - Module-level caching (sandbox created once per student file per module)
    - Automatic parameterization across multiple student code files
    - Proper test isolation per student code file

    Use this when tests need to share state or when you want to test stateful behavior.
    This fixture is more efficient for scenarios where setup is expensive.
    """
    if hasattr(request, "module") and hasattr(request.module, "autograder_config"):
        config = request.module.autograder_config
        if isinstance(config, ConfigObject) and config.workspace_mode:
            pytest.fail(
                "module_sandbox fixture cannot be used with workspace_mode=True. "
                "Replace 'module_sandbox' with 'workspace_sandbox' in your test, "
                "or set workspace_mode=False in your ConfigObject.",
                pytrace=False,
            )

    plugin = request.config.result_collector_plugin  # type: ignore[attr-defined]
    module_name = request.module.__name__

    # Get the student code file from parameterization or find it manually
    student_files = _get_student_files_from_request(request)
    student_code_file = student_files.student_code_file

    # Create cache key
    cache_key = (module_name, str(student_code_file))
    logger.debug(f"Module sandbox cache key: {cache_key}")

    # Check if we already have a cached sandbox for this module/student code combination
    if cache_key not in plugin.module_sandbox_cache:
        logger.debug(f"Cache miss for {cache_key}, creating new module sandbox")
        # Check if we already recorded an initialization error for this module/file
        if cache_key in plugin.module_init_errors:
            logger.debug(f"Found cached initialization error for {cache_key}")
            init_error = plugin.module_init_errors[cache_key]
            if init_error.ungradable_syntax:
                raise SyntaxBlockedTest(init_error.message)
            pytest.fail(init_error.message, pytrace=False)

        # Create new sandbox and cache it
        fixture, initialization_timeout = _initialize_sandbox_fixture(request, data_json, student_files)

        try:
            response = fixture.start_student_code_server(initialization_timeout=initialization_timeout)
            _check_sandbox_startup(request, response, initialization_timeout)

            # Cache the fixture for reuse within this module
            plugin.module_sandbox_cache[cache_key] = fixture
            logger.debug(f"Cached module sandbox for {cache_key}")
        except BaseException as e:
            # If initialization fails, store the error message and cleanup
            # Note: We catch BaseException because pytest.fail() raises Failed which inherits from BaseException, not Exception
            error_message = f"Module sandbox initialization failed for {student_code_file.name}: {e!s}"
            logger.debug(f"Storing initialization error for {cache_key}: {error_message}")
            stdout = e.stdout if isinstance(e, SandboxStartupFailed) and _shows_stdout(request.node) else ""
            plugin.module_init_errors[cache_key] = ModuleInitError(error_message, isinstance(e, SyntaxBlockedTest), stdout)
            fixture._cleanup()
            # Re-raise for this test
            raise
    else:
        logger.debug(f"Cache hit for {cache_key}, reusing existing module sandbox")
        # Earlier tests already showed the output so far.
        plugin.module_sandbox_cache[cache_key]._start_test_stdout()

    # Return the cached sandbox (shared across all tests for this student file)
    return plugin.module_sandbox_cache[cache_key]
    # Note: We don't cleanup here - cleanup happens at module teardown via pytest_sessionfinish


def _shows_stdout(item: pytest.Item) -> bool:
    """Whether the test's feedback includes the student's output (the default)."""
    marker = item.get_closest_marker("grading_data")
    return marker is None or marker.kwargs.get("include_stdout_feedback", True)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """
    Generate parameterized tests for sandbox and parameterized_module_sandbox fixtures.
    This is where the parameterization for multiple student code files happens.
    """
    # Check if we need to parametrize sandbox or module_sandbox
    if "sandbox" in metafunc.fixturenames or "module_sandbox" in metafunc.fixturenames:
        file_tups = _find_student_files(metafunc.module)

        if file_tups:
            file_stems = [file_tup.student_code_file.stem for file_tup in file_tups]

            # Parametrize the appropriate fixture
            if "sandbox" in metafunc.fixturenames:
                logger.debug(f"Parameterizing sandbox fixture with {len(file_tups)} student code file(s)")
                metafunc.parametrize("sandbox", file_tups, indirect=True, ids=file_stems)
            elif "module_sandbox" in metafunc.fixturenames:
                logger.debug(f"Parameterizing module_sandbox fixture with {len(file_tups)} student code file(s)")
                metafunc.parametrize("module_sandbox", file_tups, indirect=True, ids=file_stems)


def pytest_addoption(parser: pytest.Parser) -> None:
    """
    Registers command-line options for the plugin.
    """
    group = parser.getgroup("pytest_pl_autograder", "Prairielearn Python Autograder Options")

    group.addoption(
        "--data-json-path",
        action="store",
        default=None,
        help="Path to the data.json file for this grading job. If it doesn't exist, data.json next to the test file is used.",
    )
    group.addoption(
        "--worker-username",
        action="store",
        default=None,
        help="The username for the user of the worker process.",
    )


def _win32_longpath(path):
    """
    Helper function to add the long path prefix for Windows, so that shutil.copytree
     won't fail while working with paths with 255+ chars.
    TODO move this to the utils module.
    From https://github.com/gabrielcnr/pytest-datadir/blob/master/src/pytest_datadir/plugin.py
    """
    if sys.platform == "win32":
        # The use of os.path.normpath here is necessary since "the "\\?\" prefix
        # to a path string tells the Windows APIs to disable all string parsing
        # and to send the string that follows it straight to the file system".
        # (See https://docs.microsoft.com/pt-br/windows/desktop/FileIO/naming-a-file)
        normalized = os.path.normpath(path)
        if not normalized.startswith("\\\\?\\"):
            is_unc = normalized.startswith("\\\\")
            # see https://en.wikipedia.org/wiki/Path_(computing)#Universal_Naming_Convention
            if is_unc:  # then we need to insert an additional "UNC\" to the longpath prefix
                normalized = normalized.replace("\\\\", "\\\\?\\UNC\\")
            else:
                normalized = "\\\\?\\" + normalized
        return normalized
    else:
        return path


def pytest_runtest_setup(item):
    # TODO clean up this function
    marker = item.get_closest_marker("sandbox")
    if marker:
        if marker.args:
            raise ValueError("benchmark mark can't have positional arguments.")
        for name in marker.kwargs:
            if name not in (
                "max_time",
                "min_rounds",
                "min_time",
                "timer",
                "group",
                "disable_gc",
                "warmup",
                "warmup_iterations",
                "calibration_precision",
                "cprofile",
            ):
                raise ValueError(f"benchmark mark can't have {name!r} keyword argument.")


def _import_mode_was_chosen(config: Config) -> bool:
    """Whether the user passed --import-mode, on the command line, in addopts or in PYTEST_ADDOPTS."""
    args = [*config.invocation_params.args, *config.getini("addopts"), *os.environ.get("PYTEST_ADDOPTS", "").split()]
    return any(arg == "--import-mode" or arg.startswith("--import-mode=") for arg in args)


@pytest.hookimpl(trylast=True)  # force the other plugins to initialise, fixes issue with capture not being properly initialized
def pytest_configure(config: Config) -> None:
    # config.addinivalue_line("markers", "benchmark: mark a test with custom benchmark settings.")
    # bs = config._benchmarksession = BenchmarkSession(config)
    # bs.handle_loading()
    # config.pluginmanager.register(bs, "pytest-benchmark")

    # Add a marker for the sandbox fixture to set the initialization timeout
    config.addinivalue_line("markers", "sandbox_timeout(timeout_value): sets a timeout for initialization of the sandbox fixture")
    config.addinivalue_line("markers", "output(level): controls the detail level of grading failure output")

    # Every question's tests are in a file named test_student.py. pytest's default import mode
    # imports each one as the module `test_student`, so a run over several questions stops with an
    # "import file mismatch" error. The importlib mode names each module by its path instead.
    if not _import_mode_was_chosen(config):
        config.option.importmode = "importlib"

    # Only register our plugin if it hasn't been already (e.g., in case of multiple conftests)
    if not hasattr(config, "result_collector_plugin"):
        config.result_collector_plugin = ResultCollectorPlugin()  # type: ignore[attr-defined]
        config.pluginmanager.register(config.result_collector_plugin)  # type: ignore[attr-defined]


class ResultCollectorPlugin:
    collected_results: dict[str, TestResult]
    # The call result made for each test and each of its subtests, waiting for
    # pytest_runtest_logreport to say which one it was.
    pending_calls: dict[str, TestResult]
    subtest_results: dict[str, list[SubtestResult]]
    student_feedback_data: dict[str, FeedbackFixture]
    grading_data: dict[str, Any]
    module_sandbox_cache: dict[tuple[str, str], StudentFixture]
    module_init_errors: dict[tuple[str, str], ModuleInitError]
    syntax_error_details: dict[str, str]
    format_errors: list[str]  # Stores format errors (e.g., SyntaxError) that make a submission ungradable
    collection_errors: list[str]  # Stores test collection errors (grader-side failures)

    def __init__(self) -> None:
        self.collected_results = {}
        self.pending_calls = {}
        self.subtest_results = {}
        self.student_feedback_data = {}
        self.grading_data = {}
        self.module_sandbox_cache = {}
        self.module_init_errors = {}
        self.syntax_error_details = {}
        self.format_errors = []
        self.collection_errors = []

    def pytest_configure(self, config: Config) -> None:
        """
        Register our custom marker to avoid warnings.
        """
        config.addinivalue_line(
            "markers", "grading_data(name, points, include_stdout_feedback=True): Mark a test with custom data that can be injected."
        )

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        """
        Hook to detect test collection failures (grader-side errors).
        When test files cannot be imported or collected, it indicates a grader
        environment problem — not a student code issue.
        """
        if report.outcome == "failed" and report.longrepr:
            error_text = str(report.longrepr)
            self.collection_errors.append(error_text)
            logger.warning(f"Test collection error detected: {report.nodeid}")

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo) -> Iterable[None]:
        """
        Hook wrapper to capture test outcomes.
        """
        outcome = yield
        report: _pytest.reports.TestReport = outcome.get_result()  # type: ignore[attr-defined]
        marker = item.get_closest_marker("grading_data")  # Ensure the marker is registered

        if marker:
            self.grading_data[item.nodeid] = marker.kwargs

        # Make a report for the setup phase, replace with the call phase if it happens later
        if report.when == "setup":
            startup_error = call.excinfo.value if call.excinfo is not None else None
            startup_stdout = startup_error.stdout if isinstance(startup_error, SandboxStartupFailed) else ""
            self.collected_results[report.nodeid] = TestResult(report=report, call=call, stdout=startup_stdout)
            # Add a default outcome if not already set

        elif report.when == "call":
            # Get this test's stdout from the student fixture if available
            test_stdout = ""
            funcargs = getattr(item, "funcargs", None) or {}
            for fixture_name in ("sandbox", "workspace_sandbox", "module_sandbox"):
                student_fixture = funcargs.get(fixture_name)
                if isinstance(student_fixture, StudentFixture | WorkspaceFixture):
                    test_stdout = student_fixture._get_test_stdout()
                    break

            # pytest also calls this hook for each subtest, with the subtest's call info,
            # so pytest_runtest_logreport decides where the result goes.
            self.pending_calls[report.nodeid] = TestResult(report=report, call=call, stdout=test_stdout)

        fixture = None
        # This code section appears to be unused legacy code
        # The actual fixture storage is now handled in the "call" phase above

        if fixture is not None and not isinstance(fixture, StudentFixture):
            pass
            # raise TypeError(
            #     f"unexpected type for `benchmark` in funcargs, {fixture!r} must be a BenchmarkFixture instance. "
            #     "You should not use other plugins that define a `benchmark` fixture, or return and unexpected value if you do redefine it."
            # )
        # if fixture:
        #     fixture.skipped = outcome.get_result().outcome == "skipped"

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """
        Sort each call result into the test's own result or one of its subtests' results.
        """
        if report.when != "call" or report.nodeid not in self.pending_calls:
            return

        result = self.pending_calls.pop(report.nodeid)
        if isinstance(report, pytest.SubtestReport):
            self.subtest_results.setdefault(report.nodeid, []).append(
                SubtestResult(
                    label=report.context.msg,
                    outcome=report.outcome,
                    excinfo=result.call.excinfo,
                    weight=report.context.kwargs.get("weight"),
                )
            )
        else:
            self.collected_results[report.nodeid] = result

    @pytest.fixture
    def feedback(self, request: pytest.FixtureRequest) -> FeedbackFixture:
        """
        A fixture that allows tests to add feedback messages and scores.
        """
        nodeid = request.node.nodeid

        # Initialize feedback for this test if it doesn't exist
        if nodeid not in self.student_feedback_data:
            self.student_feedback_data[nodeid] = FeedbackFixture(test_id=nodeid)

        return self.student_feedback_data[nodeid]

    @pytest.hookimpl(hookwrapper=True)
    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> Iterable[None]:
        """
        Hook wrapper to process test results after the session finishes.
        Also cleans up any cached module sandboxes.
        """
        # Clean up all cached module sandboxes before processing results
        logger.debug(f"Cleaning up {len(self.module_sandbox_cache)} cached module sandbox(es)")
        for cache_key, fixture in list(self.module_sandbox_cache.items()):
            try:
                logger.debug(f"Cleaning up module sandbox for {cache_key}")
                fixture._cleanup()
            except Exception as e:
                logger.warning(f"Error cleaning up module sandbox for {cache_key}: {e}")
        self.module_sandbox_cache.clear()
        logger.debug("Module sandbox cleanup complete")

        yield  # Let other sessionfinish hooks run

        # print("\n--- Custom Test Results Summary (via Plugin Class) ---")
        # for nodeid, outcome in self.collected_results.items():
        #     print(f"Test: {nodeid} -> Outcome: {outcome}")
        # print("--------------------------------------------------")

        # # Example: Check the result of a specific test by its nodeid
        # target_nodeid = "test_example.py::test_passing_example" # Replace with a test you have
        # if target_nodeid in self.collected_results:
        #     print(f"\nResult for '{target_nodeid}': {self.collected_results[target_nodeid]}")
        # else:
        #     print(f"\n'{target_nodeid}' not found or no results collected.")

        # Collect all student feedback and generate the final report.
        final_results = []
        has_syntax_blocked_test = False

        for item in session.items:
            nodeid = item.nodeid

            # for nodeid, feedback_obj in self.student_feedback_data.items():
            grading_data = self.grading_data.setdefault(nodeid, {"name": nodeid, "points": 1})

            if nodeid not in self.collected_results:
                continue  # Skip if no results collected for this test

            test_result = self.collected_results[nodeid]
            report = test_result.report
            call = test_result.call
            if call.excinfo is not None and isinstance(call.excinfo.value, SyntaxBlockedTest):
                has_syntax_blocked_test = True
                continue
            outcome = report.outcome

            if nodeid in self.student_feedback_data:
                feedback_obj = self.student_feedback_data[nodeid]
            else:
                # Create an empty feedback object if none was created during the test
                feedback_obj = FeedbackFixture(test_id=nodeid)

            config_level = _get_config_output_level(getattr(item, "module", None))
            output_level: GradingOutputLevel = get_output_level_marker(item.get_closest_marker("output"), config_level)
            logger.debug(f"Grading output level set to: {output_level}")

            subtests = self.subtest_results.get(nodeid, [])
            subtest_weights: list[float] | None = None
            if subtests:
                try:
                    subtest_weights = get_subtest_weights(subtests)
                    feedback_obj.add_message(format_subtest_results(subtests, output_level))
                except ValueError as e:
                    feedback_obj.add_message(str(e))

            # If the test failed (in any phase), add the exception message to the feedback.
            # A test whose subtests failed is also marked failed, but without exception info.
            if report.outcome == "failed" and call.excinfo is not None:
                feedback_obj.add_message(format_failure(call.excinfo, output_level, report.when))

            # Check if stdout feedback should be included (default True)
            include_stdout_feedback = grading_data.get("include_stdout_feedback", True)
            if include_stdout_feedback and test_result.stdout.strip():
                feedback_obj.add_message(f"Student code output:{os.linesep}{test_result.stdout}")

            res_obj = feedback_obj.to_dict()
            res_obj["name"] = grading_data.get("name", nodeid)
            res_obj["max_points"] = grading_data.get("points", 1)

            if report.when in ["setup", "teardown"] and report.outcome == "failed":
                res_obj["outcome"] = "error"
            else:
                res_obj["outcome"] = outcome

            # Check if this test failed due to a module initialization error
            # If so, clear the message since it will be shown in the top-level output
            for (module_name, _file_path), init_error in self.module_init_errors.items():
                if not init_error.ungradable_syntax and nodeid.startswith(module_name.split(".")[-1]):
                    # This test is from a module with an init error, clear the repetitive message
                    res_obj["message"] = ""

            if outcome == "passed":
                if not feedback_obj.final_score_override:
                    res_obj["points_frac"] = 1.0
                # Otherwise, we just use the set points value

            elif res_obj["points_frac"] is None:
                if outcome == "failed":
                    res_obj["points_frac"] = 0.0
                elif outcome == "skipped":
                    # Skipped tests don't contribute to the score
                    # but also don't count as failures
                    res_obj["points_frac"] = 0.0
                    res_obj["outcome"] = "skipped"
                else:
                    # TODO fill in logic for other outcomes
                    # e.g., "xpassed", "xfailed", etc.
                    # For now, we raise an error for unexpected outcomes
                    raise ValueError(f"Unexpected outcome '{outcome}' for test '{nodeid}'.")

            # A test with subtests gets the weighted fraction of them that passed, and skipped
            # subtests count as failed. pytest marks the test failed when any subtest fails, so check
            # whether the test body itself raised instead. If it did, the score from above (0 or
            # set_score) stays. A test with an invalid weight gets 0.
            if subtests and report.when == "call" and call.excinfo is None and not feedback_obj.final_score_override:
                if subtest_weights is None:
                    res_obj["points_frac"] = 0.0
                    res_obj["outcome"] = "failed"
                else:
                    passed_weight = sum(w for subtest, w in zip(subtests, subtest_weights, strict=True) if subtest.outcome == "passed")
                    res_obj["points_frac"] = passed_weight / sum(subtest_weights)
                    res_obj["outcome"] = "passed" if all(subtest.outcome == "passed" for subtest in subtests) else "failed"

            res_obj["points"] = res_obj["points_frac"] * res_obj["max_points"]
            final_results.append(res_obj)

        # Determine if the submission is gradable
        is_gradable = True
        all_format_errors: list[str] = []

        # Check for test collection errors (grader-side failures)
        if self.collection_errors:
            is_gradable = False
            logger.info("Submission marked ungradable due to test collection errors")

        # Check for format errors (e.g., SyntaxError in student code)
        if self.format_errors:
            is_gradable = False
            all_format_errors.extend(self.format_errors)
            logger.info(f"Submission marked ungradable due to format errors: {self.format_errors}")

        # Check if no tests were collected at all (possible grader misconfiguration)
        if not final_results and not self.collection_errors:
            is_gradable = False
            logger.info("Submission marked ungradable: no tests were collected or run")

        total_score = sum(res["points_frac"] * res["max_points"] for res in final_results)
        total_possible_score = sum(res["max_points"] for res in final_results)

        res_dict: dict[str, Any] = {}

        if is_gradable:
            res_dict["gradable"] = True
            res_dict["score"] = total_score / total_possible_score if total_possible_score > 0 else 0
        else:
            res_dict["gradable"] = False
            if all_format_errors:
                res_dict["format_errors"] = all_format_errors
            # Include a message explaining why the submission is ungradable
            if self.collection_errors:
                res_dict["message"] = (
                    "The autograder encountered an internal error. "
                    "Please contact course staff and have them check the logs for this submission."
                )
            elif all_format_errors:
                res_dict["message"] = "Python could not parse the program. Tests that need this code did not run."
                if self.syntax_error_details:
                    res_dict["message"] += "\n\n" + "\n\n".join(self.syntax_error_details.values())

        # Keep the tests that ran available in the staff log.
        res_dict["tests"] = [] if has_syntax_blocked_test else final_results

        # Add top-level output message if there were any module initialization errors
        error_messages = []
        for init_error in self.module_init_errors.values():
            if not init_error.ungradable_syntax:
                error_messages.append(init_error.message)
                if init_error.stdout.strip():
                    error_messages.append(f"Student code output:\n{init_error.stdout}")
        if error_messages:
            res_dict["output"] = "Module initialization errors:\n" + "\n".join(error_messages)

        print_autograder_summary(session, final_results, is_gradable=is_gradable)

        # Example: Save to a JSON file
        # TODO make this configurable via command line options
        output_path = session.config.rootpath / "autograder_results.json"
        with open(output_path, "w") as f:
            json.dump(res_dict, f, indent=4, sort_keys=True)
        print(f"\nAutograder results saved to {output_path}")

        # For autograding platforms like Gradescope, you might format
        # it according to their specific JSON format.
        # Example Gradescope format:
        # {
        #   "score": 0,
        #   "output": "Overall feedback",
        #   "tests": [
        #     {"name": "Test Case 1", "score": 2, "max_score": 5, "output": "Feedback for test 1"},
        #     ...
        #   ]
        # }


def print_autograder_summary(session: pytest.Session, test_results: list[dict[str, Any]], *, is_gradable: bool) -> None:
    """
    Print a summary of the autograder results in a formatted table.
    This function is called at the end of the test session to display
    the results in a readable format.
    """
    if not session.config.pluginmanager.hasplugin("terminalreporter"):
        print("Terminal reporter plugin not found. Cannot print autograder summary.")
        return

    # Get the terminal reporter and its writer
    reporter_plugin = session.config.pluginmanager.getplugin("terminalreporter")
    if reporter_plugin is None:
        print("Terminal reporter plugin not found. Cannot print autograder summary.")
        return
    reporter: _pytest.terminal.TerminalReporter = cast(_pytest.terminal.TerminalReporter, reporter_plugin)
    writer = reporter._tw  # Access the internal TerminalWriter instance

    if not is_gradable:
        writer.line("Submission is ungradable. No grade was calculated.", bold=True)

    if not test_results:
        writer.line("No tests were run or no results collected.")
        return

    # Create a PrettyTable instance
    table = PrettyTable()
    result_header = "Score" if is_gradable else "Outcome"
    result_key = "points" if is_gradable else "outcome"
    table_headers = ["Test Name", result_header, "Feedback"]
    table.field_names = table_headers

    # Set alignment for columns
    table.align["Test Name"] = "l"
    table.align[result_header] = "c"
    table.align["Feedback"] = "l"

    # Add data rows
    for result in test_results:
        table.add_row([result["test_id"], result[result_key], result["message"]])

    # TODO this is incorrect as the fractions were changed in the display shown to PL.
    # Can fix this later since most people will just see the output shown in PL.

    if is_gradable:
        total_score, max_score = _calculate_summary_scores(test_results)
        table.add_row(["Total Score", f"{total_score}/{max_score}", ""])

    # Set table style (optional, but 'grid' is similar to previous tabulate output)
    # You can experiment with other styles like:
    # table.set_style(MARKDOWN)
    # table.set_style(SINGLE_BORDER)
    # table.set_style(DOUBLE_BORDER)
    # For a grid-like appearance, PrettyTable's default is quite good,
    # or you can explicitly set it to something like:
    # from prettytable import MSWORD_FRIENDLY, PLAIN_COLUMNS, ORGMODE
    # table.set_style(MSWORD_FRIENDLY)

    # Try to make the table fit the terminal width
    # PrettyTable's get_string method has a 'max_width' parameter for columns
    # We distribute the available width among the columns.
    terminal_width = writer.fullwidth

    # Estimate average column width, subtracting for borders and padding
    # This is a heuristic, PrettyTable will adjust
    num_columns = len(table_headers)
    estimated_col_width = (terminal_width // num_columns) - 4  # Subtract for borders/padding

    # Set max_width for each column to attempt fitting
    # PrettyTable will wrap text if it exceeds max_width
    for field in table.field_names:
        table.max_width[field] = estimated_col_width

    # Generate the table string
    # prettytable's get_string() will automatically handle column width adjustments
    # and wrapping based on max_width and terminal size.
    table_string = table.get_string()

    # Get the width of the generated table from the first line
    # Prettytable's output includes the borders, so this should be accurate.
    table_width = len(table_string.splitlines()[0])

    # Print the autograder summary as a centered header above the table
    summary_title = "Autograder Summary"
    # Calculate padding for centering. Subtract 2 for the outer '+' characters.
    # If the title is longer than the table width, just print it without centering.
    if table_width > len(summary_title) + 2:
        padding_left = (table_width - len(summary_title) - 2) // 2
        padding_right = (table_width - len(summary_title) - 2) - padding_left
        header_line = f"+{'=' * padding_left} {summary_title} {'=' * padding_right}+"
    else:
        # Fallback if the table is very narrow
        header_line = f"+{summary_title.center(table_width - 2)}+"

    writer.line(os.linesep)  # Add a newline before the custom header
    writer.line(header_line, bold=True)

    # Print the generated table using the TerminalWriter
    for line in table_string.splitlines():
        writer.line(line)

    if is_gradable:
        writer.write(f"{os.linesep}Final Grade: {total_score}/{max_score}{os.linesep}", bold=True)


def _calculate_summary_scores(test_results: list[dict[str, Any]]) -> tuple[float, float]:
    return (
        sum(result["points"] for result in test_results),
        sum(result["max_points"] for result in test_results),
    )
