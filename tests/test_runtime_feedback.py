import json

import pytest

pytest_plugins = ("pytester",)


@pytest.mark.parametrize("during_startup", [True, False], ids=["startup", "function-call"])
@pytest.mark.parametrize("notebook", [False, True], ids=["python", "notebook"])
def test_runtime_traceback_uses_submitted_line(pytester: pytest.Pytester, during_startup: bool, notebook: bool) -> None:
    filename = "submission.ipynb" if notebook else "student_code.py"
    level = "traceback" if during_startup else "friendly"
    test_file = pytester.makepyfile(
        test_runtime_submission=f"""
        from pytest_prairielearn_grader import ConfigObject

        autograder_config = ConfigObject(student_code_pattern={filename!r}, output_level={level!r})

        def test_run(sandbox):
            sandbox.query_function("divide")
        """
    )
    test_dir = pytester.mkdir(test_file.stem)
    (test_dir / "leading_code.py").write_text("# first prepended line\n# second prepended line\n", encoding="utf-8")
    code = "1 / 0\n" if during_startup else "def divide():\n    return 1 / 0\n"

    if notebook:
        nbformat = pytest.importorskip("nbformat")
        submission = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("value = 0"), nbformat.v4.new_code_cell(code)])
        nbformat.write(submission, test_dir / filename)
        filename += ", cell 2"
    else:
        (test_dir / filename).write_text(code, encoding="utf-8")

    pytester.runpytest(test_file)
    results = json.loads((pytester.path / "autograder_results.json").read_text(encoding="utf-8"))
    assert results["gradable"] is True
    assert results["score"] == 0
    (test,) = results["tests"]
    line = 1 if during_startup else 2
    assert f'File "{filename}", line {line},' in test["message"]
    assert "1 / 0" in test["message"]
    assert "ZeroDivisionError: division by zero" in test["message"]


def test_runtime_traceback_keeps_instructor_source_out_of_feedback(pytester: pytest.Pytester) -> None:
    test_file = pytester.makepyfile(
        test_instructor_runtime="""
        def test_run(sandbox):
            sandbox.query_function("divide")
        """
    )
    test_dir = pytester.mkdir(test_file.stem)
    (test_dir / "leading_code.py").write_text("def helper():\n    return 1 / 0  # instructor_only\n", encoding="utf-8")
    (test_dir / "student_code.py").write_text("def divide():\n    return helper()\n", encoding="utf-8")

    pytester.runpytest(test_file)
    results = json.loads((pytester.path / "autograder_results.json").read_text(encoding="utf-8"))
    (test,) = results["tests"]
    assert 'File "student_code.py", line 2, in divide\n    return helper()' in test["message"]
    assert "ZeroDivisionError: division by zero" in test["message"]
    assert "instructor_only" not in test["message"]


@pytest.mark.parametrize("workspace", [False, True], ids=["python", "workspace"])
def test_runtime_traceback_shows_student_line_when_library_raises(pytester: pytest.Pytester, workspace: bool) -> None:
    sandbox = "workspace_sandbox" if workspace else "sandbox"
    function = "settings_parser.parse" if workspace else "parse"
    test_file = pytester.makepyfile(
        test_library_error=f"""
        from pytest_prairielearn_grader import ConfigObject

        autograder_config = ConfigObject(output_level="friendly", workspace_mode={workspace})

        def test_run({sandbox}):
            {sandbox}.query_function({function!r}, "{{mode: 1}}")
        """
    )
    test_dir = pytester.mkdir(test_file.stem)
    code = "import json\n\n\ndef parse(text):\n    return json.loads(text)\n"
    if workspace:
        (test_dir / "student").mkdir()
        filename = "settings_parser.py"
        (test_dir / "student" / filename).write_text(code, encoding="utf-8")
    else:
        filename = "student_code.py"
        (test_dir / filename).write_text(code, encoding="utf-8")

    pytester.runpytest(test_file)
    results = json.loads((pytester.path / "autograder_results.json").read_text(encoding="utf-8"))
    (test,) = results["tests"]
    # Workspace frames keep the file's full path.
    location = f'{filename}", line 5' if workspace else f'File "{filename}", line 5'
    assert f"{location}, in parse\n    return json.loads(text)" in test["message"]
    assert 'decoder.py", line' in test["message"]
    assert "JSONDecodeError" in test["message"]
    assert "_student_code_runner.py" not in test["message"]
    assert "concurrent" not in test["message"]
