import base64
import builtins
import os
import sys
from enum import StrEnum
from typing import Any
from typing import Literal
from typing import NotRequired
from typing import TypedDict

import dill
import pytest

from ._source_feedback import SourceRange
from ._source_feedback import SyntaxDiagnostic


def format_value(value: Any, *, max_len: int = 200) -> str:
    """Return a repr of *value*, truncated for readability."""
    text = repr(value)
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text


def format_call(func_name: str, args: tuple[Any, ...], kwargs: dict[str, Any] | None) -> str:
    """Format ``func_name(args, kwargs)`` for display."""
    parts: list[str] = [format_value(a, max_len=60) for a in args]
    if kwargs:
        parts.extend(f"{k}={format_value(v, max_len=60)}" for k, v in kwargs.items())
    return f"{func_name}({', '.join(parts)})"


class GradingOutputLevel(StrEnum):
    ExceptionName = "none"
    ExceptionMessage = "message"
    FullTraceback = "traceback"
    Friendly = "friendly"


class QueryStatusCode(StrEnum):
    """
    Status codes for a query operation.
    """

    SUCCESS = "success"
    NOT_FOUND = "not_found"
    NOT_SERIALIZABLE = "not_serializable"


class FunctionStatusCode(StrEnum):
    """
    Status codes for a function execution.

    A timeout indicates that the function call did not produce a response within
    the requested interval. After this status, every later query on that sandbox
    raises SandboxStopped.

    NOT_SERIALIZABLE means the function finished but its return value can't be sent
    to the grader. The sandbox can still be used after this status.
    """

    SUCCESS = "success"
    EXCEPTION = "exception"
    TIMEOUT = "timeout"
    NOT_FOUND = "not_found"
    NOT_SERIALIZABLE = "not_serializable"


class ProcessStatusCode(StrEnum):
    """
    Status codes for a process execution.
    """

    SUCCESS = "success"
    EXCEPTION = "exception"
    TIMEOUT = "timeout"
    NO_RESPONSE = "no_response"


class ServerStatusCode(StrEnum):
    """
    Status codes for an error in the sandbox server itself, not in a specific request.
    The server closes the connection after sending one of these.
    """

    FAILURE = "failure"


class MessageType(StrEnum):
    """
    Types of the messages the grader sends to the sandbox server.
    """

    START = "start"
    START_WORKSPACE = "start_workspace"
    QUERY = "query"
    QUERY_SETUP = "query_setup"
    QUERY_FUNCTION = "query_function"


class ServerFailureResponse(TypedDict):
    status: Literal[ServerStatusCode.FAILURE]
    message: str


# TODO use some inheritance on the query and response types


class SetupQueryRequest(TypedDict):
    message_type: Literal[MessageType.QUERY_SETUP]
    var: str


class SetupQueryResponse(TypedDict):
    # Student code may have run by the time this is sent, so it's JSON only.
    status: QueryStatusCode
    value: Any
    error: str | None


class SetupSnapshotEntry(TypedDict):
    status: QueryStatusCode
    value_encoded: str
    error: str | None


class SetupSnapshotMessage(TypedDict):
    # Sent once per sandbox, after setup code and before student code, so its dill
    # payloads hold nothing from the student. Nothing sent later may be deserialized with dill.
    # Holds only the setup variables that JSON can't represent.
    message_type: Literal["setup_snapshot"]
    variables: dict[str, SetupSnapshotEntry]


class SetupSnapshotAck(TypedDict):
    message_type: Literal["setup_snapshot_ack"]


# Variable query dict types
class StudentQueryRequest(TypedDict):
    message_type: Literal[MessageType.QUERY]
    var: str
    query_timeout: float


class StudentQueryResponse(TypedDict):
    # This is meant to be deserialized into a Python object
    status: QueryStatusCode
    value: Any
    error: str | None


# Function query dict types
class StudentFunctionRequest(TypedDict):
    message_type: Literal[MessageType.QUERY_FUNCTION]
    function_name: str
    args_encoded: str  # TODO add a stronger type for the input/output of the serialized function
    kwargs_encoded: str
    query_timeout: float


class StudentFunctionResponse(TypedDict):
    # This is meant to be deserialized into a Python object
    status: FunctionStatusCode
    value: Any
    stdout: str
    stderr: str
    exception_name: str | None
    exception_message: str | None
    traceback: str | None


# Process start dict types


class ProcessStartRequest(TypedDict):
    message_type: Literal[MessageType.START]
    student_code: str
    source_ranges: list[SourceRange]
    student_file_name: str
    setup_code: str | None
    initialization_timeout: float
    import_whitelist: list[str] | None
    import_blacklist: list[str] | None
    starting_vars: dict[str, Any] | None
    builtin_whitelist: list[str] | None
    names_for_user_list: list[str] | None
    helper_modules: dict[str, str] | None  # Module name to source code


class WorkspaceStartRequest(TypedDict):
    message_type: Literal[MessageType.START_WORKSPACE]
    workspace_dir: str
    exec_entry: str | None
    setup_code: str | None
    initialization_timeout: float
    import_whitelist: list[str] | None
    import_blacklist: list[str] | None
    starting_vars: dict[str, Any] | None
    builtin_whitelist: list[str] | None
    names_for_user_list: list[str] | None
    helper_modules: dict[str, str] | None  # Module name to source code


class ProcessStartResponse(TypedDict):
    status: ProcessStatusCode
    stdout: str
    stderr: str
    execution_error: str | None
    execution_message: str | None
    execution_traceback: str
    syntax_diagnostic: NotRequired[SyntaxDiagnostic]


def serialize_object_unsafe(obj: object, *, recurse: bool = False) -> str:
    """
    Serializes an arbitrary Python object to a JSON string.
    The object is first serialized using dill, then base64 encoded.

    Args:
        obj: The object to serialize.
        recurse: Include only the globals a function refers to, rather than all of them.

    Returns:
        A JSON string representing the serialized object.
    """
    # 1. Serialize the object using dill
    dilled_bytes = dill.dumps(obj, recurse=recurse)

    # 2. Base64 encode the byte stream
    base64_encoded_bytes = base64.b64encode(dilled_bytes)

    # 3. Decode base64 bytes to a UTF-8 string for JSON storage
    return base64_encoded_bytes.decode("utf-8")


def deserialize_object_unsafe(base64_string: str) -> object:
    """
    Deserializes a Python object from a JSON string.

    The string is expected to contain a base64-encoded, dill-serialized
    object.

    Returns:
        The deserialized Python object.
    """

    # 1. Encode the base64 string back to bytes
    base64_encoded_bytes = base64_string.encode("utf-8")

    # 2. Base64 decode the bytes
    dilled_bytes = base64.b64decode(base64_encoded_bytes)

    # 3. Deserialize the object using dill
    return dill.loads(dilled_bytes)  # noqa: S301


def get_builtins(builtin_whitelist: list[str] | None) -> dict[str, Any]:
    """
    Returns a dictionary of safe built-in functions and exceptions.
    This is used to restrict the built-ins available in the student code execution environment.
    From https://github.com/zopefoundation/RestrictedPython/blob/master/src/RestrictedPython/Guards.py
    """
    final_builtins = {}

    _safe_names = (
        "__build_class__",
        "None",
        "False",
        "True",
        "abs",
        "bool",
        "bytes",
        "callable",
        "chr",
        "complex",
        "divmod",
        "float",
        "hash",
        "hex",
        "id",
        "int",
        "isinstance",
        "issubclass",
        "len",
        "oct",
        "ord",
        "pow",
        "print",
        "range",
        "repr",
        "round",
        "slice",
        "sorted",
        "str",
        "set",
        "list",
        "dict",
        "tuple",
        "zip",
        "enumerate",
        "min",
        "max",
        "map",
        # Not in RestrictedPython's list, but they don't give student code anything that plain Python
        # syntax doesn't. Courses commonly use them, and without them, correct solutions fail with a
        # NameError.
        "all",
        "any",
        "ascii",
        "bin",
        "bytearray",
        "classmethod",
        "Ellipsis",
        "filter",
        "format",
        "frozenset",
        "iter",
        "next",
        "NotImplemented",
        "object",
        "property",
        "reversed",
        "staticmethod",
        "sum",
        "super",
        "type",
    )

    _safe_exceptions = (
        "ArithmeticError",
        "AssertionError",
        "AttributeError",
        "BaseException",
        "BufferError",
        "BytesWarning",
        "DeprecationWarning",
        "EOFError",
        "EnvironmentError",
        "Exception",
        "FloatingPointError",
        "FutureWarning",
        "GeneratorExit",
        "IOError",
        "ImportError",
        "ImportWarning",
        "IndentationError",
        "IndexError",
        "KeyError",
        "KeyboardInterrupt",
        "LookupError",
        "MemoryError",
        "NameError",
        "NotImplementedError",
        "OSError",
        "OverflowError",
        "PendingDeprecationWarning",
        "ReferenceError",
        "RuntimeError",
        "RuntimeWarning",
        "StopIteration",
        "SyntaxError",
        "SyntaxWarning",
        "SystemError",
        "SystemExit",
        "TabError",
        "TypeError",
        "UnboundLocalError",
        "UnicodeDecodeError",
        "UnicodeEncodeError",
        "UnicodeError",
        "UnicodeTranslateError",
        "UnicodeWarning",
        "UserWarning",
        "ValueError",
        "Warning",
        "ZeroDivisionError",
    )

    for name in _safe_names:
        final_builtins[name] = getattr(builtins, name)

    for name in _safe_exceptions:
        final_builtins[name] = getattr(builtins, name)

    # TODO raise exception if the name is not in the built-ins?
    if builtin_whitelist is not None:
        # Filter the built-ins based on the whitelist
        for name in builtin_whitelist:
            if name not in final_builtins:
                final_builtins[name] = getattr(builtins, name)

    return final_builtins


def drop_privileges(user_name: str) -> None:
    """Sets the process user and group to the specified non-root user."""
    if sys.platform == "win32":
        raise NotImplementedError("Dropping privileges is not supported on Windows.")

    # pwd module is only available on Unix systems
    import pwd  # noqa: PLC0415

    try:
        # Get the UID and GID for the target user (e.g., 'nobody')
        pwnam = pwd.getpwnam(user_name)
        target_uid = pwnam.pw_uid
        target_gid = pwnam.pw_gid
    except KeyError:
        raise ValueError(f"User '{user_name}' not found.") from None

    # 1. Drop the supplementary groups inherited from root. Without this the sandbox keeps root's
    # groups (including group 0), so group permissions wouldn't restrict it. This must happen while
    # still root, before setuid.
    os.setgroups([])

    # 2. Set the real and effective GID
    # NOTE: Set GID before UID, as changing UID may restrict GID changes
    os.setgid(target_gid)
    os.setegid(target_gid)

    # 3. Set the real and effective UID
    os.setuid(target_uid)
    os.seteuid(target_uid)


def get_output_level_marker(marker: pytest.Mark | None, config_level: str | None = None) -> GradingOutputLevel:
    if marker and marker.kwargs and "level" in marker.kwargs:
        try:
            # 2. Attempt to convert the marker value to the Enum member
            return GradingOutputLevel(marker.kwargs["level"])

        except ValueError as e:
            # 3. If conversion fails, the input value is invalid.
            # Pytest will treat this unhandled exception as a test failure.

            valid_levels = [level.value for level in GradingOutputLevel]

            raise ValueError(
                f"Invalid 'level' value '{marker.kwargs['level']}' in the 'output_level' marker. "
                f"Must be one of the following: {', '.join(valid_levels)}"
            ) from e

    # Fall back to config-level default if provided
    if config_level is not None:
        try:
            return GradingOutputLevel(config_level)
        except ValueError:
            pass

    return GradingOutputLevel.Friendly
