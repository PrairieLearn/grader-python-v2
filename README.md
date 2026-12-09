# pytest-prairielearn-grader

A pytest plugin for autograding Python code in [PrairieLearn](https://www.prairielearn.com/). Student code runs in isolated subprocess sandboxes with configurable security restrictions, timeouts, and detailed feedback.

## Installation

```bash
pip install pytest-prairielearn-grader
```

For notebook grading support:

```bash
pip install pytest-prairielearn-grader[notebook]
```

## Quick Start

See [quick_start.md](quick_start.md) for a full tutorial with PrairieLearn integration examples.

To convert a question from the legacy Python grader (`prairielearn/grader-python`), follow
[converting.md](converting.md). It's written so that you can hand it to an AI coding agent.

## Key Features

### Sandboxed Execution

Student code runs in a separate subprocess via Unix sockets, providing:
- Security isolation from the grading harness
- Import whitelist/blacklist enforcement
- Builtin function restrictions
- Timeout enforcement
- Privilege dropping (Unix)

### Student-Friendly Feedback Mode

Control how much information students see when their code fails. The default is `"friendly"`. Use `@pytest.mark.output(level=...)` per test, or set `output_level` globally in your `ConfigObject`:

```python
from pytest_prairielearn_grader import ConfigObject

autograder_config = ConfigObject(
    output_level="traceback",  # Global default for all tests
)
```

**Output levels:**
| Level | Shows |
|-------|-------|
| `"friendly"` | Only the exception message, with no class name *(default)*. If a call to a student function raised the error, this includes the traceback from the student's code. |
| `"none"` | Exception class name only (e.g., `AssertionError`) |
| `"message"` | Exception name + first line of message |
| `"traceback"` | Full exception with traceback |

When feedback includes a traceback from wrapped code, it points to the original submission line or notebook cell.

Per-test markers override the global setting:

```python
@pytest.mark.output(level="traceback")
@pytest.mark.grading_data(name="Test add", points=5)
def test_add(sandbox: StudentFixture) -> None:
    assert_fn_equal(sandbox, "add", args=(2, 3), expected=5)
```

### Assertion Helpers

Student-friendly assertion functions that produce clean, readable failure messages:

```python
from pytest_prairielearn_grader.assertions import assert_equal, assert_fn_equal

@pytest.mark.grading_data(name="Test calculation", points=5)
def test_calc(sandbox: StudentFixture) -> None:
    # Produces: "Checking: add(2, 3)\nExpected output: 5\nYour code output: 4\n..."
    assert_fn_equal(sandbox, "add", args=(2, 3), expected=5)
```

Available helpers:
- `assert_equal(actual, expected)` — compare any values
- `assert_approx_equal(actual, expected, rtol=1e-5, atol=1e-8)` — numeric comparison
- `assert_fn_equal(sandbox, func_name, args=..., expected=...)` — call + compare
- `assert_fn_approx_equal(sandbox, func_name, args=..., expected=...)` — call + approx compare
- `assert_true(condition)` / `assert_false(condition)` — boolean checks
- `assert_plot_equal(plot, expected)` — compare a matplotlib plot with a reference plot
- `assert_tensor_allclose(actual, expected, rtol=1e-5, atol=1e-8)` — compare PyTorch tensors within a tolerance (torch image)
- `assert_tensor_equal(actual, expected)` — compare PyTorch tensors exactly (torch image)

### Partial Credit Across Inputs

Check each input in a `subtests.test()` block, using pytest's built-in `subtests` fixture. The
test gets the fraction of blocks that passed, and the student sees the first few failures:

```python
@pytest.mark.grading_data(name="Check random values", points=3)
def test_random_values(sandbox: StudentFixture, subtests: pytest.Subtests) -> None:
    for n in [2, 3, 5, 8, 13]:
        with subtests.test():
            assert_fn_equal(sandbox, "fib", args=(n,), expected=fib(n))
```

After a call to student code times out, the sandbox stops answering queries, so the remaining
inputs fail without running. See [Checking Many Inputs](quick_start.md#checking-many-inputs).

### Ungradable Submission Detection

When student code has a `SyntaxError`, the grader marks the submission as **ungradable** (`"gradable": false` in results), which preserves the student's grading attempt. The feedback points to the original submission line or notebook cell when Python provides a location. The student sees the syntax error without test results. Any tests that ran are listed in the staff log. Syntax errors whose cause cannot be determined at the boundary between the submission and grading code are always ungradable.

```python
# Opt out if you want syntax errors to score 0 instead:
autograder_config = ConfigObject(
    syntax_errors_ungradable=False,
)
```

The grader also detects test collection failures (grader-side errors) and marks those as ungradable with a message for course staff.

### ConfigObject

Type-safe, immutable configuration for all autograder settings:

```python
from pytest_prairielearn_grader import ConfigObject

autograder_config = ConfigObject(
    sandbox_timeout=2.0,
    import_whitelist=["numpy", "math"],
    builtin_whitelist=["getattr"],
    output_level="friendly",
    syntax_errors_ungradable=True,
    starting_vars={"coefficient": 10},
    names_for_user=["coefficient"],
)
```

See [ConfigObject documentation](src/pytest_prairielearn_grader/config.py) for all options.

## Results JSON Format

The autograder produces `autograder_results.json` with the following structure:

```json
{
    "gradable": true,
    "score": 0.85,
    "tests": [
        {
            "test_id": "test_student.py::test_function[student_code]",
            "name": "Test Function",
            "max_points": 5,
            "points": 5.0,
            "points_frac": 1.0,
            "outcome": "passed",
            "message": ""
        }
    ]
}
```

When a submission is ungradable:

```json
{
    "gradable": false,
    "format_errors": ["SyntaxError: invalid syntax (line 3)"],
    "message": "Python could not parse the program. Tests that need this code did not run.",
    "tests": []
}
```

## Development

```bash
# Install dev dependencies
pip install -e ".[dev]"

# Run tests
uv run pytest tests -p no:prairielearn-grader

# Run specific scenario
uv run pytest tests/test_autograder_scenarios.py -k "test_friendly_feedback" -v

# Format
ruff format src/ tests/

# Lint
ruff check src/ tests/ --fix

# Type check
mypy src/
```

## Docker Images

- `prairielearn/grader-python-pytest:latest` — full image with numpy, pandas, matplotlib, sympy
- `prairielearn/grader-python-pytest:lite` — minimal image with core dependencies only
- `prairielearn/grader-python-pytest:torch` — full image plus a CPU build of PyTorch, torchvision, and torchinfo. See the [PyTorch grading](quick_start.md#pytorch-grading) section of the quick start guide.

## Related Issues

- [PrairieLearn #11137 — Redesign of Python Autograder](https://github.com/PrairieLearn/PrairieLearn/issues/11137)
- [PrairieLearn #13739 — New Python autograder tracking issue](https://github.com/PrairieLearn/PrairieLearn/issues/13739)
- [PrairieLearn #12113 — Customizable external grader test case visibility](https://github.com/PrairieLearn/PrairieLearn/issues/12113)
- [PrairieLearn #9636 — Mark submission as ungradable](https://github.com/PrairieLearn/PrairieLearn/issues/9636)
- [PrairieLearn #14143 — OOM/SIGKILL handling](https://github.com/PrairieLearn/PrairieLearn/issues/14143)
