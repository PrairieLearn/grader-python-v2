"""
How replies travel from the sandbox to the grader.

Student code runs in the sandbox's process, so the grader treats every reply as untrusted. Replies
are JSON, never pickles: loading a pickle can run code, and Connection.recv() loads one. The grader
reads them with Connection.recv_bytes() and decodes them here, which also checks each field's type.

Requests go the other way, from the grader to the sandbox, so they can use Connection.send().
"""

import json
from collections.abc import Callable
from typing import Any
from typing import TypeVar
from typing import cast

from .utils import FunctionStatusCode
from .utils import ProcessStartResponse
from .utils import ProcessStatusCode
from .utils import QueryStatusCode
from .utils import ServerStatusCode
from .utils import SetupQueryResponse
from .utils import SetupSnapshotEntry
from .utils import SetupSnapshotMessage
from .utils import StudentFunctionResponse
from .utils import StudentQueryResponse

T = TypeVar("T")

MAX_REPLY_MIB = 100
MAX_REPLY_BYTES = MAX_REPLY_MIB * 1024 * 1024


class InvalidReplyError(Exception):
    """The sandbox sent something that isn't a valid reply."""


class SandboxFailureError(Exception):
    """The sandbox reported that it failed and is stopping."""


def encode_reply(reply: Any) -> bytes:
    return json.dumps(reply).encode("utf-8")


def _decode_json(data: str | bytes) -> Any:
    # RecursionError is for deeply nested JSON. The other errors are all ValueErrors.
    try:
        return json.loads(data)
    except (ValueError, RecursionError) as e:
        raise InvalidReplyError(f"it isn't valid JSON ({type(e).__name__})") from e


def _object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InvalidReplyError(f"{name} isn't an object")
    return value


def _string(fields: dict[str, Any], name: str) -> str:
    value = fields.get(name)
    if not isinstance(value, str):
        raise InvalidReplyError(f"'{name}' isn't a string")
    return value


def _optional_string(fields: dict[str, Any], name: str) -> str | None:
    return None if fields.get(name) is None else _string(fields, name)


def _status(fields: dict[str, Any], status_type: Callable[[str], T]) -> T:
    status = _string(fields, "status")
    try:
        return status_type(status)
    except ValueError as e:
        raise InvalidReplyError("'status' isn't a known status") from e


def _decode_reply(data: bytes) -> dict[str, Any]:
    reply = _object(_decode_json(data), "it")
    if reply.get("status") == ServerStatusCode.FAILURE:
        raise SandboxFailureError(_string(reply, "message"))
    return reply


def _value(reply: dict[str, Any], succeeded: bool) -> Any:
    # The sandbox encodes the value separately, so that a value JSON can't represent is reported as
    # NOT_SERIALIZABLE rather than failing the whole reply.
    return _decode_json(_string(reply, "value")) if succeeded else None


def decode_query_response(data: bytes) -> StudentQueryResponse:
    reply = _decode_reply(data)
    status = _status(reply, QueryStatusCode)
    return {
        "status": status,
        "value": _value(reply, status == QueryStatusCode.SUCCESS),
        "error": _optional_string(reply, "error"),
    }


def decode_setup_query_response(data: bytes) -> SetupQueryResponse:
    return cast(SetupQueryResponse, decode_query_response(data))


def decode_function_response(data: bytes) -> StudentFunctionResponse:
    reply = _decode_reply(data)
    status = _status(reply, FunctionStatusCode)
    return {
        "status": status,
        "value": _value(reply, status == FunctionStatusCode.SUCCESS),
        "stdout": _string(reply, "stdout"),
        "stderr": _string(reply, "stderr"),
        "exception_name": _optional_string(reply, "exception_name"),
        "exception_message": _optional_string(reply, "exception_message"),
        "traceback": _optional_string(reply, "traceback"),
    }


def decode_start_response(data: bytes) -> ProcessStartResponse:
    reply = _decode_reply(data)
    response: ProcessStartResponse = {
        "status": _status(reply, ProcessStatusCode),
        "stdout": _string(reply, "stdout"),
        "stderr": _string(reply, "stderr"),
        "execution_error": _optional_string(reply, "execution_error"),
        "execution_message": _optional_string(reply, "execution_message"),
        "execution_traceback": _string(reply, "execution_traceback"),
    }
    if reply.get("syntax_diagnostic") is not None:
        diagnostic = _object(reply["syntax_diagnostic"], "'syntax_diagnostic'")
        response["syntax_diagnostic"] = {
            "summary": _string(diagnostic, "summary"),
            "detail": _string(diagnostic, "detail"),
        }
        if diagnostic.get("grader_log") is not None:
            response["syntax_diagnostic"]["grader_log"] = _string(diagnostic, "grader_log")
        if "ambiguous" in diagnostic:
            response["syntax_diagnostic"]["ambiguous"] = diagnostic["ambiguous"] is True
    return response


def decode_setup_snapshot(data: bytes) -> SetupSnapshotMessage:
    reply = _decode_reply(data)
    if reply.get("message_type") != "setup_snapshot":
        raise InvalidReplyError("it isn't the setup snapshot")
    variables: dict[str, SetupSnapshotEntry] = {}
    for name, value in _object(reply.get("variables"), "'variables'").items():
        entry = _object(value, "a setup variable")
        variables[name] = {
            "status": _status(entry, QueryStatusCode),
            "value_encoded": _string(entry, "value_encoded"),
            "error": _optional_string(entry, "error"),
        }
    return {"message_type": "setup_snapshot", "variables": variables}
