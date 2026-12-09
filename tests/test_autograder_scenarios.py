import json
import math
import platform
import shutil
import sys
from collections import defaultdict
from pathlib import Path

import pytest

pytest_plugins = ("pytester",)
platform  # noqa: B018

# --- Configuration ---
# The root directory where your scenario folders are located
SCENARIO_ROOT = Path(__file__).parent / "scenario_root"

# The file you want to copy into each scenario directory.
# This could be your autograder's conftest.py, or a specific test file.
# FILE_TO_COPY = Path(__file__).parent / "scenario_root" / "scenario.py"

CONVERSION_DICT = {
    "error": "errors",
    "passed": "passed",
    "failed": "failed",
    "skipped": "skipped",
}


# --- Helper Functions ---
def print_file_structure(path: Path, indent: str = "") -> None:
    """Recursively prints the file structure of a given directory."""
    print("-" * 100)

    for item in path.iterdir():
        print(indent + item.name)
        if item.is_dir():
            print_file_structure(item, indent + "  ")


def get_scenario_dirs(root_dir: Path):
    """
    Discovers all scenario directories within the given root_dir
    that start with 'test_'.
    """
    scenario_dirs = []
    for item in root_dir.iterdir():
        if item.is_dir() and item.name.startswith("test_"):
            scenario_dirs.append(item)

    return scenario_dirs


# --- Test Function with pytester ---
@pytest.mark.parametrize("scenario_dir", get_scenario_dirs(SCENARIO_ROOT), ids=lambda d: d.name)
def test_autograder_scenario_with_pytester(pytester: pytest.Pytester, scenario_dir: Path) -> None:
    """
    Tests each autograder scenario using the pytester fixture:
    1. Copies all files from the scenario directory (and the common testing file)
       into pytester's isolated test directory.
    2. Runs pytest within that isolated environment.
    3. Asserts on the pytest outcome (passed, failed, etc.) and captured stdout/stderr.
    """
    # Skip privilege_drop test on Windows since it requires Unix-specific functionality
    if sys.platform == "win32" and scenario_dir.name == "test_privilege_drop":
        pytest.skip("Privilege dropping tests only run on Unix systems")

    print(f"\n--- Running scenario: {scenario_dir.name} with pytester ---")

    # Ensure the common file to copy exists
    # if not FILE_TO_COPY.exists():
    #     pytest.fail(f"Error: FILE_TO_COPY '{FILE_TO_COPY}' does not exist.")

    # 1. Copy all files from the scenario directory into pytester's test directory
    # pytester.makepyfile() is for creating files with content,
    # pytester.copy_example() is good for copying directories or specific files.
    # We will iterate and copy all files from the scenario_dir and the common file.
    pytester_scenario_dir = pytester.mkdir(scenario_dir.name)

    new_file_name = scenario_dir.name + ".py"
    expected_outcome_dict = None

    # Copy files from the specific scenario directory
    for item in scenario_dir.iterdir():
        if item.is_file():
            if item.name == "scenario.py":
                # print("in the scenario.py branch", scenario_dir.name)
                pytester.path.joinpath(new_file_name).write_text(item.read_text())  # Copy the file content
            elif item.name == "expected_outcome.json":
                expected_outcome_dict = json.loads(item.read_text())
            elif item.name != "__init__.py":  # Ignore __init__.py files
                pytester_scenario_dir.joinpath(item.name).write_text(item.read_text())  # Copy the file content
                # print(f"Copied '{item.name}' to pytester's testdir.")
        elif item.is_dir():
            # Copy subdirectories recursively (needed for workspace scenarios)
            shutil.copytree(item, pytester_scenario_dir / item.name)

    if expected_outcome_dict is None:
        pytest.fail(f"Error: expected_outcome.json not found in scenario directory '{scenario_dir.name}'.")

    # You can pass additional arguments to pytest here, e.g., '-s' for print statements
    result = pytester.runpytest("-v", new_file_name)

    results_obj = json.loads((pytester.path / "autograder_results.json").read_text())

    """
    #NOTE uncomment this to save the results object to a file
    output_path = scenario_dir / "autograder_output.json"
    print(output_path)
    with open(output_path, "w") as f:
        json.dump(results_obj, f, indent=4, sort_keys=True)
    """

    expected_data_obj = expected_outcome_dict["expected_data_object"]

    # Check gradable field
    expected_gradable = expected_data_obj.get("gradable", True)
    actual_gradable = results_obj.get("gradable", True)
    assert expected_gradable == actual_gradable, f"Gradable mismatch: expected {expected_gradable}, got {actual_gradable}"

    # If submission is ungradable, check format_errors and message but skip score/test checks
    if not expected_gradable:
        if "format_errors" in expected_data_obj:
            assert "format_errors" in results_obj, "Expected 'format_errors' field in ungradable results"
            for expected_err in expected_data_obj["format_errors"]:
                found = any(expected_err in actual_err for actual_err in results_obj["format_errors"])
                assert found, f"Expected format error '{expected_err}' not found in {results_obj['format_errors']}"

        if "message" in expected_data_obj:
            assert "message" in results_obj, "Expected 'message' field in results"
            assert expected_data_obj["message"] in results_obj["message"], (
                f"Message mismatch: expected '{expected_data_obj['message']}' in '{results_obj['message']}'"
            )

        # Syntax-blocked submissions can omit test results while pytest still reports setup errors.
        if expected_data_obj.get("tests") == []:
            assert results_obj["tests"] == []
        elif "tests" in expected_data_obj:
            outcome_dict: defaultdict[str, int] = defaultdict(int)
            test_results_obj = {test_result["test_id"]: test_result for test_result in results_obj["tests"]}
            for expected_test in expected_data_obj["tests"]:
                test_id = expected_test["test_id"]
                assert test_id in test_results_obj, f"Test '{test_id}' not found in results."
                actual_test = test_results_obj[test_id]
                assert actual_test["outcome"] == expected_test["outcome"], f"Outcome mismatch for test '{test_id}'."
                if "message" in expected_test:
                    assert expected_test["message"] in actual_test["message"], f"Message mismatch for test '{test_id}'."
                outcome_dict[CONVERSION_DICT[actual_test["outcome"]]] += 1
            result.assert_outcomes(**outcome_dict)
        return

    assert math.isclose(expected_data_obj["score"], results_obj["score"])

    # Check for the output field if it exists in expected outcome
    if "output" in expected_data_obj:
        assert "output" in results_obj, "Expected 'output' field in results but it was not present"
        expected_output = expected_data_obj["output"]
        actual_output = results_obj["output"]
        # Check if expected output is a substring of actual output (to allow for flexibility)
        # Normalize line endings before comparing (Windows uses \r\n, Unix uses \n)
        assert expected_output.replace("\r\n", "\n") in actual_output.replace("\r\n", "\n"), (
            f"Expected output '{expected_output}' not found in actual output '{actual_output}'"
        )

    outcome_dict = defaultdict(int)

    # TODO add tests for the tests object
    test_results_obj = {test_result["test_id"]: test_result for test_result in results_obj["tests"]}
    for expected_test in expected_data_obj["tests"]:
        test_id = expected_test["test_id"]

        # TODO make this not depend on the file name
        assert test_id in test_results_obj, f"Test '{test_id}' not found in results."
        actual_test = test_results_obj[test_id]

        # NOTE the message here is just a pattern that has to be contained in the actual message
        # this is to avoid issues with longer messages
        expected_message = expected_test.get("message")

        if expected_message is not None:
            # Normalize line endings before comparing (Windows uses \r\n, Unix uses \n)
            normalized_expected = expected_message.replace("\r\n", "\n")
            normalized_actual = actual_test["message"].replace("\r\n", "\n")
            assert normalized_expected in normalized_actual, (
                f"Message mismatch for test '{test_id}'.\nassert {normalized_expected!r} in {normalized_actual!r}"
            )

        # The expected images are their labels, since the PNG bytes depend on the matplotlib version.
        if "images" in expected_test:
            actual_images = actual_test.get("images", [])
            assert [image.get("label") for image in actual_images] == expected_test["images"], f"Images mismatch for test '{test_id}'."
            assert all(image["url"].startswith("data:image/png;base64,") for image in actual_images)

        assert actual_test["max_points"] == expected_test["max_points"], f"Max points mismatch for test '{test_id}'."
        assert math.isclose(expected_test["points_frac"], actual_test["points_frac"]), f"Points fraction mismatch for test '{test_id}'."
        assert math.isclose(expected_test["points"], actual_test["points"]), f"Points mismatch for test '{test_id}'."
        assert actual_test["outcome"] == expected_test["outcome"], f"Outcome mismatch for test '{test_id}'."
        outcome_dict[CONVERSION_DICT[actual_test["outcome"]]] += 1

    result.assert_outcomes(**outcome_dict)

    # For a scenario where student code is expected to fail:
    # result.assert_outcomes(failed=1, passed=1) # If one test fails and one passes

    # You can also inspect stdout and stderr if your plugin prints output
    # result.stdout.fnmatch_lines(


@pytest.mark.parametrize("syntax_errors_ungradable", [True, False])
def test_syntax_error_test_results(pytester: pytest.Pytester, syntax_errors_ungradable: bool) -> None:
    test_file = pytester.makepyfile(
        test_mixed_syntax_submission=f"""
        from pytest_prairielearn_grader import ConfigObject

        autograder_config = ConfigObject(syntax_errors_ungradable={syntax_errors_ungradable})

        def test_independent():
            pass

        def test_student_code(sandbox):
            assert sandbox.query("value") == 1
    """
    )
    pytester.mkdir(test_file.stem).joinpath("student_code.py").write_text("value =\n")

    result = pytester.runpytest(test_file)
    result.assert_outcomes(passed=1, errors=1)
    results = json.loads((pytester.path / "autograder_results.json").read_text())
    assert results["gradable"] is not syntax_errors_ungradable
    if not syntax_errors_ungradable:
        assert results["score"] == 0.5
        assert [(test["points"], test["max_points"]) for test in results["tests"]] == [(1, 1), (0, 1)]
        result.stdout.fnmatch_lines(["Final Grade: 1.0/2"])
        return

    assert "score" not in results
    assert results["tests"] == []
    result.stdout.re_match_lines(
        [
            r"Submission is ungradable\. No grade was calculated\.",
            r".*\| +Outcome +\|.*",
            r".*\| +passed +\|.*",
        ]
    )
    result.stdout.no_fnmatch_line("*Total Score*")
    result.stdout.no_fnmatch_line("*Final Grade:*")
