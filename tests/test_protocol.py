import json
import multiprocessing
from collections.abc import Callable
from collections.abc import Iterator
from multiprocessing.connection import Connection
from typing import Any

import numpy as np
import pytest
import scipy.sparse as sp

from pytest_prairielearn_grader import fixture as fixture_module
from pytest_prairielearn_grader._protocol import InvalidReplyError
from pytest_prairielearn_grader._protocol import SandboxFailureError
from pytest_prairielearn_grader._protocol import decode_function_response
from pytest_prairielearn_grader._protocol import decode_query_response
from pytest_prairielearn_grader._protocol import decode_setup_snapshot
from pytest_prairielearn_grader._protocol import decode_start_response
from pytest_prairielearn_grader._protocol import encode_reply
from pytest_prairielearn_grader.fixture import SandboxStopped
from pytest_prairielearn_grader.fixture import StudentFixture
from pytest_prairielearn_grader.fixture import _SandboxBase
from pytest_prairielearn_grader.json_utils import from_json
from pytest_prairielearn_grader.json_utils import to_json

QUERY_REPLY = {"status": "success", "value": "[1, 2]", "error": None}
FUNCTION_REPLY = {
    "status": "success",
    "value": "3",
    "stdout": "hi",
    "stderr": "",
    "exception_name": None,
    "exception_message": None,
    "traceback": None,
}
START_REPLY = {
    "status": "success",
    "stdout": "",
    "stderr": "",
    "execution_error": None,
    "execution_message": None,
    "execution_traceback": "",
}
SNAPSHOT_REPLY = {"message_type": "setup_snapshot", "variables": {"f": {"status": "success", "value_encoded": "eA==", "error": None}}}


def test_valid_replies_are_decoded() -> None:
    assert decode_query_response(encode_reply(QUERY_REPLY))["value"] == [1, 2]
    assert decode_function_response(encode_reply(FUNCTION_REPLY))["value"] == 3
    assert decode_start_response(encode_reply(START_REPLY)) == START_REPLY
    assert decode_setup_snapshot(encode_reply(SNAPSHOT_REPLY)) == SNAPSHOT_REPLY


@pytest.mark.parametrize(
    ("decode", "reply"),
    [
        (decode_query_response, []),
        (decode_query_response, {}),
        (decode_query_response, QUERY_REPLY | {"status": "unknown"}),
        (decode_query_response, QUERY_REPLY | {"status": ["success"]}),
        (decode_query_response, QUERY_REPLY | {"value": [1, 2]}),
        (decode_query_response, QUERY_REPLY | {"value": "not json"}),
        (decode_query_response, QUERY_REPLY | {"value": "[" * 200_000}),
        (decode_query_response, QUERY_REPLY | {"error": 1}),
        (decode_function_response, FUNCTION_REPLY | {"stdout": None}),
        (decode_function_response, FUNCTION_REPLY | {"traceback": {}}),
        (decode_start_response, START_REPLY | {"execution_message": []}),
        (decode_start_response, START_REPLY | {"syntax_diagnostic": "text"}),
        (decode_start_response, START_REPLY | {"syntax_diagnostic": {"summary": "text"}}),
        (decode_setup_snapshot, START_REPLY),
        (decode_setup_snapshot, SNAPSHOT_REPLY | {"variables": []}),
        (decode_setup_snapshot, SNAPSHOT_REPLY | {"variables": {"f": {"status": "success"}}}),
    ],
)
def test_malformed_replies_are_rejected(decode: Callable[[bytes], Any], reply: Any) -> None:
    with pytest.raises(InvalidReplyError):
        decode(json.dumps(reply).encode())


def test_unknown_fields_are_dropped() -> None:
    assert "extra" not in decode_query_response(encode_reply(QUERY_REPLY | {"extra": 1}))


def test_sandbox_failure_is_reported() -> None:
    with pytest.raises(SandboxFailureError, match="it broke"):
        decode_start_response(encode_reply({"status": "failure", "message": "it broke"}))


class RunningProcess:
    exitcode = None

    def join(self, timeout: float | None = None) -> None:
        pass


@pytest.fixture
def connected() -> Iterator[tuple[_SandboxBase, Connection]]:
    """A sandbox fixture whose replies are written by the test instead of a child process."""
    grader_conn, sandbox_conn = multiprocessing.Pipe()
    sandbox = _SandboxBase(None, None, None, None, None, None)
    sandbox._conn = grader_conn
    sandbox.process = RunningProcess()  # type: ignore[assignment]
    yield sandbox, sandbox_conn
    grader_conn.close()
    sandbox_conn.close()


def test_pickled_reply_is_rejected_without_being_loaded(
    connected: tuple[_SandboxBase, Connection], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, sandbox_conn = connected
    monkeypatch.setattr(sandbox._conn.__class__, "recv", lambda self: pytest.fail("The grader unpickled a reply"))
    sandbox_conn.send(QUERY_REPLY)  # Connection.send pickles

    with pytest.raises(RuntimeError, match="invalid reply"):
        sandbox.query("x")
    # A reply after an invalid one isn't trusted, even if it's valid.
    sandbox_conn.send_bytes(encode_reply(QUERY_REPLY))
    with pytest.raises(RuntimeError, match="invalid reply"):
        sandbox.query("x")


def test_oversized_reply_is_rejected(connected: tuple[_SandboxBase, Connection], monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, sandbox_conn = connected
    monkeypatch.setattr(fixture_module, "MAX_REPLY_BYTES", 10)
    sandbox_conn.send_bytes(encode_reply(QUERY_REPLY))
    with pytest.raises(RuntimeError, match="larger than the 100 MiB limit"):
        sandbox.query_function("f")
    with pytest.raises(RuntimeError, match="larger than the 100 MiB limit"):
        sandbox.query("x")


@pytest.mark.parametrize(
    "value",
    [
        {"_type": "np_scalar", "_concrete_type": "array", "_value": "1"},
        {"_type": "np_scalar", "_concrete_type": "missing", "_value": "1"},
        {"_type": "sparse", "_format": "dia", "_shape": [1, 1], "_data": [1]},
        {"_type": "sparse", "_format": "csr", "_shape": [2, 2], "_data": [1.0], "_indices": [7], "_indptr": [0, 1, 1]},
    ],
)
def test_from_json_rejects_names_and_indices_to_json_never_produces(value: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        from_json(value)


def test_from_json_rejects_unknown_torch_dtype() -> None:
    pytest.importorskip("torch")
    with pytest.raises(ValueError, match="unknown dtype"):
        from_json({"_type": "torch_tensor", "_dtype": "tensor", "_value": [1]})


@pytest.mark.parametrize("scalar_type", [np.float32, np.float64, np.longdouble, np.int8, np.uint64, np.complex128])
def test_numpy_scalars_still_round_trip(scalar_type: Any) -> None:
    restored = from_json(json.loads(json.dumps(to_json(scalar_type(3)))))
    assert restored == 3
    assert type(restored) is scalar_type


@pytest.mark.parametrize("fmt", ["csr", "csc", "coo"])
def test_sparse_values_still_round_trip(fmt: str) -> None:
    matrix = sp.csr_matrix(np.array([[0, 1.5], [2.5, 0]])).asformat(fmt)
    np.testing.assert_array_equal(from_json(json.loads(json.dumps(to_json(matrix)))).toarray(), matrix.toarray())


def test_late_setup_reply_is_not_read_by_a_later_query(connected: tuple[_SandboxBase, Connection]) -> None:
    sandbox, sandbox_conn = connected
    with pytest.raises(TimeoutError, match="setup variable 'x'"):
        StudentFixture.query_setup_raw(sandbox, "x", query_timeout=0.01)  # type: ignore[arg-type]
    sandbox_conn.send_bytes(encode_reply(QUERY_REPLY))
    with pytest.raises(SandboxStopped):
        sandbox.query("y")
