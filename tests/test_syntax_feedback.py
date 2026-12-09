import json

import pytest

from pytest_prairielearn_grader._syntax_feedback import SourceRange
from pytest_prairielearn_grader._syntax_feedback import syntax_diagnostic

pytest_plugins = ("pytester",)


@pytest.mark.parametrize("source_kind", ["trailing", "setup", "notebook", "boundary", "ambiguous", "scored", "workspace"])
def test_syntax_failure_feedback(pytester: pytest.Pytester, source_kind: str) -> None:
    test_dir = pytester.mkdir("test_submission")
    workspace_mode = source_kind == "workspace"
    sandbox = "workspace_sandbox" if workspace_mode else "sandbox"
    pattern = "submission.ipynb" if source_kind == "notebook" else "student_code*.py"
    pytester.makepyfile(
        test_submission=f"""
        from pytest_prairielearn_grader import ConfigObject

        autograder_config = ConfigObject(
            student_code_pattern={pattern!r},
            notebook_cell_tag={"#grade" if source_kind == "notebook" else None!r},
            syntax_errors_ungradable={source_kind not in {"trailing", "setup", "ambiguous", "scored"}},
            workspace_mode={workspace_mode},
            workspace_exec_entry={"main.py" if workspace_mode else None!r},
        )

        def test_student({sandbox}):
            raise AssertionError("A syntax error should prevent this test from running")

        def test_independent():
            pass
        """
    )
    (test_dir / "leading_code.py").write_text("# prepended\n", encoding="utf-8")

    if source_kind == "notebook":
        nbformat = pytest.importorskip("nbformat")
        notebook = nbformat.v4.new_notebook(
            cells=[
                nbformat.v4.new_markdown_cell("Instructions"),
                nbformat.v4.new_code_cell("#grade\nvalue = 1"),
                nbformat.v4.new_code_cell("#ungraded\nvalue = 2"),
                nbformat.v4.new_code_cell("#grade\nvalue ="),
            ]
        )
        nbformat.write(notebook, test_dir / "submission.ipynb")
    elif workspace_mode:
        (test_dir / "student").mkdir()
        (test_dir / "student" / "main.py").write_text("# student comment\nvalue =\n", encoding="utf-8")
    elif source_kind == "trailing":
        (test_dir / "student_code.py").write_text("value = (\n    1\n", encoding="utf-8")
        (test_dir / "trailing_code.py").write_text(")\ninstructor_only =\n", encoding="utf-8")
    elif source_kind == "setup":
        (test_dir / "student_code.py").write_text("value = 1\n", encoding="utf-8")
        (test_dir / "setup_code.py").write_text("instructor_only =\n", encoding="utf-8")
    elif source_kind == "ambiguous":
        (test_dir / "leading_code.py").write_text("try:\n", encoding="utf-8")
        (test_dir / "student_code.py").write_text("    value = 1\n", encoding="utf-8")
        (test_dir / "trailing_code.py").write_text("excpet Exception:\n    instructor_only = 1\n", encoding="utf-8")
    else:
        (test_dir / "student_code.py").write_text("try:\n    pass\n", encoding="utf-8")
        (test_dir / "trailing_code.py").write_text("check = True\n", encoding="utf-8")

    run = pytester.runpytest("test_submission.py")
    run.assert_outcomes(passed=1, errors=1)
    results = json.loads((pytester.path / "autograder_results.json").read_text(encoding="utf-8"))

    if source_kind == "scored":
        assert results["gradable"] is True
        assert results["score"] == 0.5
        assert 'File "student_code.py", line 2\n    pass' in results["tests"][0]["message"]
        assert "expected 'except' or 'finally' block" in results["tests"][0]["message"]
        return

    assert results["gradable"] is False
    assert "score" not in results
    assert [test["test_id"] for test in results["tests"]] == ["test_submission.py::test_independent"]
    if source_kind in {"trailing", "setup"}:
        assert "internal error" in results["message"]
        assert "instructor_only" not in json.dumps(results)
        line = 2 if source_kind == "trailing" else 1
        assert f"{source_kind}_code.py, line {line}" in run.stdout.str()
    elif source_kind == "ambiguous":
        (diagnostic,) = results["format_errors"]
        assert "The grader could not determine which code caused it" in diagnostic
        assert "Tests that need this code did not run" in results["message"]
        assert "excpet" not in json.dumps(results)
        assert "instructor_only" not in json.dumps(results)
        assert "trailing_code.py, line 1" in run.stdout.str()
    elif source_kind == "notebook":
        assert 'File "submission.ipynb, cell 4", line 2\n    value =' in results["message"]
        assert "^" in results["message"]
    elif workspace_mode:
        assert 'File "main.py", line 2\n    value =' in results["message"]
    else:
        assert 'File "student_code.py", line 2\n    pass' in results["message"]
        assert "expected 'except' or 'finally' block" in results["message"]


@pytest.mark.parametrize(
    ("prefix", "student", "footer", "expected_file", "ambiguous"),
    [
        ("# header", "value = 1 " + chr(92), "assert True", "student_code.py", False),
        ("# header", 'value = """left open', 'value = """footer"""', "student_code.py", False),
        ("# header", 'doc = """oops', "check = True", "student_code.py", False),
        ('doc = """oops', "value = 1", "", "leading_code.py", False),
        ("if True:", "value = 1", "", "leading_code.py", True),
        ("try:", "    value = 1", "excpet Exception:", "trailing_code.py", True),
    ],
)
def test_syntax_error_at_wrapper_boundary(prefix: str, student: str, footer: str, expected_file: str, ambiguous: bool) -> None:
    source = f"{prefix}\n\n{student}\n{footer}"
    ranges = [
        SourceRange(1, 1, "leading_code.py", grader_code=True),
        SourceRange(3, 3, "student_code.py"),
        SourceRange(4, 4, "trailing_code.py", grader_code=True),
    ]
    with pytest.raises(SyntaxError) as exc_info:
        compile(source, "student_code.py", "exec")

    result = syntax_diagnostic(exc_info.value, source, "student_code.py", ranges)
    assert result.get("ambiguous", False) is ambiguous
    if expected_file == "student_code.py":
        assert "grader_log" not in result
        assert f"{expected_file}, line 1" in result["summary"]
        assert student in result["detail"]
    else:
        assert f"{expected_file}, line 1" in result["grader_log"]
        assert not result["detail"]
