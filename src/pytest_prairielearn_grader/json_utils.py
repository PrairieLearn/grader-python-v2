import json
from io import StringIO
from typing import Any


def to_json(v: Any) -> Any:
    module = type(v).__module__.split(".")[0]
    if module == "numpy":
        import numpy as np

        if isinstance(v, np.number):
            return {
                "_type": "np_scalar",
                "_concrete_type": type(v).__name__,
                "_value": str(v),
            }
        elif isinstance(v, np.bool_):
            return {
                "_type": "np_bool",
                "_value": str(v),
            }
        elif isinstance(v, np.ndarray):
            if np.isrealobj(v):
                return {"_type": "ndarray", "_value": v.tolist(), "_dtype": str(v.dtype)}
            elif np.iscomplexobj(v):
                return {
                    "_type": "complex_ndarray",
                    "_value": {"real": v.real.tolist(), "imag": v.imag.tolist()},
                    "_dtype": str(v.dtype),
                }
    elif module == "pandas":
        import numpy as np
        import pandas as pd

        if isinstance(v, pd.DataFrame):
            # The next lines of code are required to address the JSON table-orient
            # generating numeric keys instead of strings for an index sequence with
            # only numeric values (c.f. pandas-dev/pandas#46392)
            df_modified_names = v.copy()

            if df_modified_names.columns.dtype in (np.float64, np.int64):  # type: ignore
                df_modified_names.columns = df_modified_names.columns.astype("string")

            # For version 2 storing a data frame, we use the table orientation alongside of
            # enforcing a date format to allow for passing datetime and missing (`pd.NA`/`np.nan`) values
            # Details: https://pandas.pydata.org/docs/reference/api/pandas.read_json.html
            # Convert to JSON string with escape characters
            encoded_json_str_df = df_modified_names.to_json(orient="table", date_format="iso")
            # Export to native JSON structure
            pure_json_df = json.loads(encoded_json_str_df)

            return {"_type": "dataframe_v2", "_value": pure_json_df}
    elif module == "scipy":
        import scipy.sparse as sp

        if sp.issparse(v):
            return _sparse_to_json(v)
    elif module == "matplotlib":
        from pytest_prairielearn_grader.matplotlib_json import is_plot
        from pytest_prairielearn_grader.matplotlib_json import plot_to_json

        if is_plot(v):
            return plot_to_json(v)
    elif module == "torch":
        import torch

        if isinstance(v, torch.Tensor):
            # Detach from any autograd graph and move to CPU so the tensor serializes
            # whether or not it carries gradients or lives on an accelerator.
            detached = v.detach().cpu()
            return {
                "_type": "torch_tensor",
                "_value": detached.tolist(),
                "_dtype": str(detached.dtype).removeprefix("torch."),
            }
    else:
        return v

    return v


def _sparse_to_json(v: Any) -> dict[str, Any]:
    """Serialize a scipy.sparse matrix or array to a JSON-safe dict.

    CSR, CSC and COO keep their native index arrays so the matrix round-trips exactly,
    including the student's own ordering of entries. Other formats are stored as COO.
    """
    fmt = v.format
    if fmt not in ("csr", "csc", "coo"):
        v = v.tocoo()
        fmt = "coo"

    import scipy.sparse as sp

    result: dict[str, Any] = {
        "_type": "sparse",
        "_format": fmt,
        "_container": "array" if isinstance(v, sp.sparray) else "matrix",
        "_shape": list(v.shape),
        "_data": to_json(v.data),
    }
    if fmt == "coo":
        result["_row"] = v.row.tolist()
        result["_col"] = v.col.tolist()
    else:
        result["_indices"] = v.indices.tolist()
        result["_indptr"] = v.indptr.tolist()
    return result


def is_json_transportable(v: Any) -> bool:
    """
    Return True if to_json and from_json can carry this value without changing what it is.

    This is deliberately strict: tuples, sets, non-string dict keys and subclasses would change
    type or fail in JSON, so they return False. to_json only converts NumPy and pandas values
    at the top level, so they return False when nested. Keep this in step with to_json.
    """
    module = type(v).__module__.split(".")[0]
    if module == "numpy":
        import numpy as np

        if isinstance(v, np.ndarray):
            return v.dtype.kind in "biufc"
        return isinstance(v, np.number | np.bool_)
    if module == "pandas":
        import pandas as pd

        return isinstance(v, pd.DataFrame)
    try:
        return _is_plain_json(v)
    except RecursionError:
        return False


def _is_plain_json(v: Any) -> bool:
    if type(v) in (type(None), bool, int, float, str):
        return True
    if type(v) is list:
        return all(_is_plain_json(item) for item in v)
    if type(v) is dict:
        return all(type(key) is str and _is_plain_json(item) for key, item in v.items())
    return False


def _has_value_fields(v, fields: list[str]) -> bool:
    """Return True if all fields in the '_value' dictionary are present."""
    return "_value" in v and isinstance(v["_value"], dict) and all(field in v["_value"] for field in fields)


def from_json(v_json) -> Any:
    if isinstance(v_json, dict) and "_type" in v_json:
        if v_json["_type"] == "complex":
            if _has_value_fields(v_json, ["real", "imag"]):
                return complex(v_json["_value"]["real"], v_json["_value"]["imag"])
            else:
                raise ValueError("variable of type complex should have value with real and imaginary pair")
        elif v_json["_type"] == "np_bool":
            import numpy as np

            if "_value" in v_json:
                return np.bool_(v_json["_value"] == "True")
            else:
                raise ValueError("variable of type np_bool should have value")
        elif v_json["_type"] == "np_scalar":
            import numpy as np

            if "_concrete_type" in v_json and "_value" in v_json:
                scalar_type = getattr(np, v_json["_concrete_type"], None)
                # This can come from student code, so don't let it name anything but a number type.
                if not (isinstance(scalar_type, type) and issubclass(scalar_type, np.number)):
                    raise ValueError("variable of type np_scalar has an unknown concrete type")
                return scalar_type(v_json["_value"])
            else:
                raise ValueError(f"variable of type {v_json['_type']} needs both concrete type and value information")
        elif v_json["_type"] == "ndarray":
            import numpy as np

            if "_value" in v_json:
                if "_dtype" in v_json:
                    return np.array(v_json["_value"]).astype(v_json["_dtype"])
                else:
                    return np.array(v_json["_value"])
            else:
                raise ValueError("variable of type ndarray should have value")
        elif v_json["_type"] == "complex_ndarray":
            import numpy as np

            if _has_value_fields(v_json, ["real", "imag"]):
                if "_dtype" in v_json:
                    return (np.array(v_json["_value"]["real"]) + np.array(v_json["_value"]["imag"]) * 1j).astype(v_json["_dtype"])
                else:
                    return np.array(v_json["_value"]["real"]) + np.array(v_json["_value"]["imag"]) * 1j
            else:
                raise ValueError("variable of type complex_ndarray should have value with real and imaginary pair")
        elif v_json["_type"] == "dataframe_v2":
            import pandas as pd

            # Convert native JSON back to a string representation so that
            # pandas read_json() can process it.
            value_str = StringIO(json.dumps(v_json["_value"]))
            return pd.read_json(value_str, orient="table")
        elif v_json["_type"] == "matplotlib_figure":
            from pytest_prairielearn_grader.matplotlib_json import plot_from_json

            if "_value" in v_json:
                return plot_from_json(v_json["_value"])
            else:
                raise ValueError("variable of type matplotlib_figure should have value")
        elif v_json["_type"] == "sparse":
            return _sparse_from_json(v_json)
        elif v_json["_type"] == "torch_tensor":
            import torch

            if "_value" not in v_json:
                raise ValueError("variable of type torch_tensor should have value")
            dtype = getattr(torch, v_json["_dtype"], None) if "_dtype" in v_json else None
            if "_dtype" in v_json and not isinstance(dtype, torch.dtype):
                raise ValueError("variable of type torch_tensor has an unknown dtype")
            return torch.tensor(v_json["_value"], dtype=dtype)
        else:
            raise ValueError("variable has unknown type {}".format(v_json["_type"]))
    return v_json


def _sparse_from_json(v_json: dict[str, Any]) -> Any:
    """Reconstruct a scipy.sparse matrix or array from the dict produced by `_sparse_to_json`."""
    import numpy as np
    import scipy.sparse as sp

    fmt = v_json["_format"]
    if fmt not in ("csr", "csc", "coo"):
        raise ValueError("variable of type sparse has an unknown format")
    suffix = "array" if v_json.get("_container") == "array" else "matrix"
    constructor = getattr(sp, f"{fmt}_{suffix}")
    data = from_json(v_json["_data"])
    shape = tuple(v_json["_shape"])

    if fmt == "coo":
        coords = (np.array(v_json["_row"]), np.array(v_json["_col"]))
        return constructor((data, coords), shape=shape)
    indices = np.array(v_json["_indices"])
    indptr = np.array(v_json["_indptr"])
    matrix = constructor((data, indices, indptr), shape=shape)
    # The constructor only partly checks the indices, and scipy's compiled code trusts them.
    matrix.check_format(full_check=True)
    return matrix


def from_server_json(v_json: dict) -> Any:
    """
    Copy of the corresponding function from `prairielearn.conversion_utils` that is used to convert JSON serialized values from the server.

    https://github.com/PrairieLearn/PrairieLearn/blob/master/apps/prairielearn/python/prairielearn/conversion_utils.py
    """
    if isinstance(v_json, dict) and "_type" in v_json:
        if v_json["_type"] == "complex":
            if _has_value_fields(v_json, ["real", "imag"]):
                return complex(v_json["_value"]["real"], v_json["_value"]["imag"])
            else:
                raise ValueError("variable of type complex should have value with real and imaginary pair")
        elif v_json["_type"] == "np_scalar":
            import numpy as np

            if "_concrete_type" in v_json and "_value" in v_json:
                return getattr(np, v_json["_concrete_type"])(v_json["_value"])
            else:
                raise ValueError(f"variable of type {v_json['_type']} needs both concrete type and value information")
        elif v_json["_type"] == "ndarray":
            import numpy as np

            if "_value" in v_json:
                if "_dtype" in v_json:
                    return np.array(v_json["_value"]).astype(v_json["_dtype"])
                else:
                    return np.array(v_json["_value"])
            else:
                raise ValueError("variable of type ndarray should have value")
        elif v_json["_type"] == "complex_ndarray":
            import numpy as np

            if _has_value_fields(v_json, ["real", "imag"]):
                if "_dtype" in v_json:
                    return (np.array(v_json["_value"]["real"]) + np.array(v_json["_value"]["imag"]) * 1j).astype(v_json["_dtype"])
                else:
                    return np.array(v_json["_value"]["real"]) + np.array(v_json["_value"]["imag"]) * 1j
            else:
                raise ValueError("variable of type complex_ndarray should have value with real and imaginary pair")
        elif v_json["_type"] == "dataframe":
            import pandas as pd

            if _has_value_fields(v_json, ["index", "columns", "data"]):
                val = v_json["_value"]
                return pd.DataFrame(index=val["index"], columns=val["columns"], data=val["data"])
            else:
                raise ValueError("variable of type dataframe should have value with index, columns, and data")
        elif v_json["_type"] == "dataframe_v2":
            import pandas as pd

            # Convert native JSON back to a string representation so that
            # pandas read_json() can process it.
            value_str = StringIO(json.dumps(v_json["_value"]))
            return pd.read_json(value_str, orient="table")
        elif v_json["_type"] == "networkx_graph":
            import networkx as nx

            return nx.adjacency_graph(v_json["_value"])
        else:
            raise ValueError(f"variable has unknown type {v_json['_type']}")
    raise ValueError(f"Expected a JSON object with a '_type' field, but got: {v_json}")
