from pathlib import Path

from rift.agents import test_runner
from rift.agents.classifier import failure_classifier_agent


def test_classifier_parses_junit_xml_mypy_and_ruff_diagnostics(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "src" / "math_ops.py").write_text(
        "def divide(a: int, b: int) -> float:\n"
        "    return a / b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_math.py").write_text(
        "from src.math_ops import divide\n"
        "def test_divide():\n"
        "    assert divide(1, 0) == 0\n",
        encoding="utf-8",
    )

    junit_xml = tmp_path / "junit.xml"
    junit_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites><testsuite name="pytest" tests="1" failures="1">'
        '<testcase classname="tests.test_math" name="test_divide">'
        '<failure message="ZeroDivisionError: division by zero" type="ZeroDivisionError">'
        f'File "{repo / "tests" / "test_math.py"}", line 3, in test_divide\n'
        f'File "{repo / "src" / "math_ops.py"}", line 2, in divide\n'
        'ZeroDivisionError: division by zero'
        '</failure></testcase></testsuite></testsuites>',
        encoding="utf-8",
    )

    state = {
        "clone_path": str(repo),
        "source_files": ["src/math_ops.py"],
        "test_files": ["tests/test_math.py"],
        "raw_test_output": "src/math_ops.py:2: ZeroDivisionError: division by zero",
        "junit_xml_path": str(junit_xml),
        "ruff_ran": True,
        "ruff_diagnostics": [
            {"file": "src/math_ops.py", "line": 1, "code": "F401", "message": "`os` imported but unused"}
        ],
        "mypy_output": (
            'src/math_ops.py:2: error: Incompatible return value type (got "int", expected "float")  [return-value]\n'
            'src/math_ops.py:1: error: Cannot find implementation or library stub for module named "missingpkg"  [import-not-found]'
        ),
        "current_iteration": 1,
        "initial_errors_count": None,
    }

    res = failure_classifier_agent(state)
    errors = res["detected_errors"]
    by_type = {(e["file"], e["line"], e["bug_type"]): e for e in errors}

    assert ("src/math_ops.py", 2, "LOGIC") in by_type
    assert by_type[("src/math_ops.py", 2, "LOGIC")]["test_name"] == "test_divide"
    assert by_type[("src/math_ops.py", 2, "LOGIC")]["test_file"] == "tests/test_math.py"
    assert ("src/math_ops.py", 1, "LINTING") in by_type
    assert ("src/math_ops.py", 2, "TYPE_ERROR") in by_type
    assert ("src/math_ops.py", 1, "IMPORT") in by_type
    assert res["initial_errors_count"] == len(errors)


def test_classifier_preserves_init_reexports_and_type_checking_imports(tmp_path):
    repo = tmp_path / "pkg_repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "from .core import Helper\n"
        "if TYPE_CHECKING:\n"
        "    from .types import HeavyType\n"
        "__all__ = ['Helper']\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "core.py").write_text("class Helper:\n    pass\n", encoding="utf-8")

    state = {
        "clone_path": str(repo),
        "source_files": ["pkg/__init__.py", "pkg/core.py"],
        "test_files": [],
        "raw_test_output": "",
        "ruff_ran": False,
        "ruff_diagnostics": [],
        "mypy_output": "",
        "current_iteration": 1,
    }

    res = failure_classifier_agent(state)
    # Neither Helper (__all__) nor HeavyType (TYPE_CHECKING) should be flagged unused
    assert res["detected_errors"] == []


def test_test_runner_treats_zero_collected_tests_exit_code_5_as_failed(tmp_path):
    repo = tmp_path / "empty_tests_repo"
    repo.mkdir()
    (repo / "test_empty.py").write_text("# intentionally empty\n", encoding="utf-8")

    state = {
        "run_id": "zero-tests",
        "clone_path": str(repo),
        "sandbox_dir": str(tmp_path / "sbx"),
        "artifacts_dir": str(tmp_path / "artifacts"),
        "sandbox_driver": "local_venv",
        "source_files": [],
        "test_files": ["test_empty.py"],
        "ci_plan": {"test_command": ["pytest", "--tb=short", "-v"]},
        "current_iteration": 0,
        "max_iterations": 5,
        "iteration_history": [],
        "skip_dep_install": True,
    }

    res = test_runner.test_runner_agent(state)
    assert res["ci_cd_passed"] is False
    assert "0 tests" in res["raw_test_output"].lower()
