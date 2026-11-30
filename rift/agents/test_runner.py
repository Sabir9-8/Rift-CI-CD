"""
TestDiscoveryAgent - Executes real CI test, lint, and typecheck commands inside the SandboxDriver.
"""

import os
import json
import ast
import shutil
import logging
import datetime
import tempfile
from pathlib import Path
from typing import Dict, Any, List, Optional

from rift.state import AgentState
from rift.events import emit_event
from rift.sandbox import get_sandbox_driver, SandboxResult

logger = logging.getLogger("rift.agents.test_runner")


def _resolve_sandbox_dir(state: AgentState, clone_path: Path) -> Path:
    """Place sandbox venv/home/tmp cleanly outside the cloned git repository."""
    if state.get("sandbox_dir"):
        return Path(state["sandbox_dir"])
    run_id = state.get("run_id") or clone_path.name
    runs_dir = Path(os.environ.get("RIFT_RUNS_DIR") or tempfile.gettempdir()) / "rift_sandboxes"
    return runs_dir / str(run_id)


def _resolve_artifacts_dir(state: AgentState, sandbox_dir: Path) -> Path:
    """Resolve per-run artifacts directory outside the git working tree."""
    if state.get("artifacts_dir"):
        artifacts_dir = Path(state["artifacts_dir"])
    else:
        artifacts_dir = sandbox_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    return artifacts_dir


def _tool_available_in_sandbox(tool_name: str, sandbox_dir: Path) -> bool:
    """Check whether a CLI tool exists in the sandbox venv or system PATH."""
    bin_dir = "Scripts" if os.name == "nt" else "bin"
    venv_tool = sandbox_dir / "venv" / bin_dir / tool_name
    return venv_tool.exists() or shutil.which(tool_name) is not None


def _run_sandbox_cmd(
    cmd: List[str],
    cwd: Path,
    sandbox_dir: Path,
    driver_name: str,
    timeout: int = 120,
) -> SandboxResult:
    driver = get_sandbox_driver(driver_name)
    return driver.run_command(cmd, workspace=cwd, sandbox_dir=sandbox_dir, timeout=timeout)


def _parse_ruff_json(raw_stdout: str, clone_path: Path) -> List[Dict[str, Any]]:
    """Parse `ruff check --output-format=json` diagnostics cleanly."""
    if not raw_stdout or not raw_stdout.strip():
        return []
    try:
        items = json.loads(raw_stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []

    diagnostics: List[Dict[str, Any]] = []
    clone_prefix = str(clone_path.resolve())
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_file = str(item.get("filename") or "")
        try:
            rel_file = str(Path(raw_file).resolve().relative_to(clone_prefix)).replace("\\", "/")
        except Exception:
            rel_file = raw_file.replace(str(clone_path) + "/", "").replace("\\", "/")
        loc = item.get("location") or {}
        diagnostics.append({
            "file": rel_file,
            "line": int(loc.get("row") or 1),
            "column": int(loc.get("column") or 1),
            "code": str(item.get("code") or ""),
            "message": str(item.get("message") or ""),
        })
    return diagnostics


def _ast_exports_and_type_checking_names(tree: ast.AST) -> set[str]:
    """Collect names listed in __all__ or imported inside `if TYPE_CHECKING:` blocks."""
    preserved: set[str] = set()
    for node in getattr(tree, "body", []):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                        for elt in node.value.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                preserved.add(elt.value)
        elif isinstance(node, ast.If):
            test = node.test
            is_tc = (
                (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING")
                or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")
            )
            if is_tc:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Import):
                        for alias in sub.names:
                            preserved.add(alias.asname or alias.name.split(".")[0])
                    elif isinstance(sub, ast.ImportFrom):
                        for alias in sub.names:
                            preserved.add(alias.asname or alias.name)
    return preserved


def test_runner_agent(state: AgentState) -> Dict[str, Any]:
    """Agent node that runs real CI tests, ruff, and mypy inside the isolated sandbox."""
    iteration = state.get("current_iteration", 0) + 1
    max_iterations = state.get("max_iterations", 5)
    clone_path = Path(state["clone_path"])
    test_files = state.get("test_files", [])
    ci_plan = state.get("ci_plan") or {}
    driver_name = state.get("sandbox_driver") or os.environ.get("SANDBOX_DRIVER") or "local_venv"
    sandbox_dir = _resolve_sandbox_dir(state, clone_path)
    artifacts_dir = _resolve_artifacts_dir(state, sandbox_dir)

    logger.info(
        f"--- [TestDiscoveryAgent] Running Iteration {iteration}/{max_iterations} "
        f"(driver={driver_name}, source={ci_plan.get('source', 'default')}) ---"
    )
    now_ts = datetime.datetime.now().strftime("%H:%M:%S")

    driver = get_sandbox_driver(driver_name)
    venv_marker = sandbox_dir / "venv"
    setup_failed_output = ""

    if not venv_marker.exists():
        install_deps = not bool(state.get("skip_dep_install", False))
        setup_res = driver.setup_environment(
            workspace=clone_path,
            sandbox_dir=sandbox_dir,
            install_deps=install_deps,
        )
        if setup_res.returncode != 0:
            setup_failed_output = (
                f"Sandbox environment setup failed (exit {setup_res.returncode}):\n"
                f"{setup_res.stderr or setup_res.stdout}"
            )
            logger.warning(setup_failed_output[:300])

    test_output = ""
    passed = False
    junit_xml_path: Optional[str] = None
    ruff_diagnostics: List[Dict[str, Any]] = []
    ruff_ran = False
    mypy_output = ""

    if setup_failed_output:
        test_output = setup_failed_output
        passed = False
    elif test_files:
        base_cmd = list(ci_plan.get("test_command") or ["pytest", "--tb=short", "-v"])
        is_pytest = base_cmd[0] == "pytest" or (
            len(base_cmd) >= 3 and base_cmd[:3] == ["python3", "-m", "pytest"]
        )
        junit_file = artifacts_dir / f"junit_iter_{iteration}.xml"
        cmd = list(base_cmd)
        if is_pytest and not any(a.startswith("--junitxml") for a in cmd):
            cmd.append(f"--junitxml={junit_file}")

        logger.info(f"Executing test command in sandbox: {' '.join(cmd)}")
        res = _run_sandbox_cmd(cmd, cwd=clone_path, sandbox_dir=sandbox_dir, driver_name=driver_name, timeout=120)
        test_output = (res.stdout or "") + "\n" + (res.stderr or "")

        missing_pytest = (
            res.returncode == 127
            or "no module named pytest" in test_output.lower()
            or "pytest: command not found" in test_output.lower()
            or "no such file or directory: 'pytest'" in test_output.lower()
        )
        if res.returncode != 0 and missing_pytest:
            logger.info("pytest unavailable in sandbox; falling back to python3 -m unittest...")
            res = _run_sandbox_cmd(
                ["python3", "-m", "unittest", "discover", "-s", ".", "-v"],
                cwd=clone_path,
                sandbox_dir=sandbox_dir,
                driver_name=driver_name,
                timeout=120,
            )
            test_output = (res.stdout or "") + "\n" + (res.stderr or "")
            is_pytest = False

        if is_pytest and junit_file.exists():
            junit_xml_path = str(junit_file)

        no_tests_collected = (
            (is_pytest and res.returncode == 5)
            or (not is_pytest and "ran 0 tests" in test_output.lower())
        )
        if no_tests_collected:
            test_output = (
                f"Test runner collected 0 tests (exit code {res.returncode}).\n{test_output}"
            )
            tests_passed = False
        else:
            tests_passed = (
                (not res.timed_out)
                and (res.returncode == 0)
                and ("FAILED" not in test_output)
                and ("ERROR:" not in test_output)
            )

        lint_passed = True
        lint_cmd = ci_plan.get("lint_command")
        if lint_cmd and _tool_available_in_sandbox(lint_cmd[0], sandbox_dir):
            ruff_res = _run_sandbox_cmd(
                list(lint_cmd), cwd=clone_path, sandbox_dir=sandbox_dir, driver_name=driver_name, timeout=60
            )
            if ruff_res.returncode != 127:
                ruff_ran = True
                if lint_cmd[0] == "ruff":
                    ruff_diagnostics = _parse_ruff_json(ruff_res.stdout, clone_path)
                if ruff_res.returncode != 0 or ruff_diagnostics:
                    lint_passed = False
                    if not ruff_diagnostics and (ruff_res.stdout or ruff_res.stderr):
                        test_output += f"\n[LINT OUTPUT]\n{ruff_res.stdout}\n{ruff_res.stderr}"

        type_passed = True
        type_cmd = ci_plan.get("typecheck_command")
        if type_cmd and _tool_available_in_sandbox(type_cmd[0], sandbox_dir):
            mypy_res = _run_sandbox_cmd(
                list(type_cmd), cwd=clone_path, sandbox_dir=sandbox_dir, driver_name=driver_name, timeout=90
            )
            if mypy_res.returncode != 127 and mypy_res.returncode != 0:
                type_passed = False
                mypy_output = (mypy_res.stdout or "") + "\n" + (mypy_res.stderr or "")
                test_output += f"\n[MYPY OUTPUT]\n{mypy_output}"

        passed = tests_passed and lint_passed and type_passed
    else:
        logger.info("No test files detected; running sandbox py_compile and lint checks...")
        syntax_errors = []
        for src_file in state.get("source_files", []):
            full_path = clone_path / src_file
            res = _run_sandbox_cmd(
                ["python3", "-m", "py_compile", str(full_path)],
                cwd=clone_path,
                sandbox_dir=sandbox_dir,
                driver_name=driver_name,
                timeout=15,
            )
            if res.returncode != 0:
                syntax_errors.append(f"{src_file}: {res.stderr or res.stdout}")

        lint_cmd = ci_plan.get("lint_command") or [
            "ruff", "check", ".", "--select=E9,F401,F811,F821,F841", "--output-format=json"
        ]
        if not syntax_errors:
            if _tool_available_in_sandbox(lint_cmd[0], sandbox_dir):
                ruff_res = _run_sandbox_cmd(
                    list(lint_cmd), cwd=clone_path, sandbox_dir=sandbox_dir, driver_name=driver_name, timeout=60
                )
                if ruff_res.returncode != 127:
                    ruff_ran = True
                    ruff_diagnostics = _parse_ruff_json(ruff_res.stdout, clone_path)

            if ruff_ran:
                passed = len(ruff_diagnostics) == 0
                test_output = (
                    "All Python files compiled and passed ruff checks."
                    if passed
                    else "Ruff detected static issues:\n"
                    + "\n".join(f"{d['file']}:{d['line']} [{d['code']}] {d['message']}" for d in ruff_diagnostics)
                )
            else:
                ast_issues = []
                for src_file in state.get("source_files", []):
                    full_path = clone_path / src_file
                    if not full_path.exists():
                        continue
                    try:
                        code = full_path.read_text(encoding="utf-8", errors="replace")
                        tree = ast.parse(code, filename=str(full_path))
                        preserved = _ast_exports_and_type_checking_names(tree)
                        imports = {}
                        for node in ast.walk(tree):
                            if isinstance(node, ast.Import):
                                for alias in node.names:
                                    name = alias.asname or alias.name.split(".")[0]
                                    if name not in preserved:
                                        imports[name] = node.lineno
                            elif isinstance(node, ast.ImportFrom):
                                for alias in node.names:
                                    if alias.name != "*":
                                        name = alias.asname or alias.name
                                        if name not in preserved:
                                            imports[name] = node.lineno
                        used = set()
                        for node in ast.walk(tree):
                            if isinstance(node, (ast.Import, ast.ImportFrom)):
                                continue
                            if isinstance(node, ast.Name):
                                used.add(node.id)
                            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                                used.add(node.value.id)
                        for imp_name, lno in imports.items():
                            if imp_name not in used:
                                ast_issues.append(f"{src_file}:{lno} Unused import '{imp_name}' (LINTING)")
                    except Exception:
                        pass

                passed = len(ast_issues) == 0
                test_output = (
                    "All Python files compiled cleanly."
                    if passed
                    else "Static verification detected issues:\n" + "\n".join(ast_issues)
                )
        else:
            passed = False
            test_output = "\n".join(syntax_errors)

    status_str = "passed" if passed else "failed"
    iteration_entry = {
        "iteration": iteration,
        "max_iterations": max_iterations,
        "status": status_str,
        "timestamp": now_ts,
        "output_preview": test_output[:400],
    }

    emit_event(
        "ITERATION_UPDATE",
        state=state,
        iteration=iteration,
        max_iterations=max_iterations,
        status=status_str,
        timestamp=now_ts,
        output_preview=test_output[:400],
    )

    new_history = list(state.get("iteration_history", []))
    new_history.append(iteration_entry)

    logger.info(f"Iteration {iteration}/{max_iterations} result: {status_str.upper()}")

    return {
        "current_iteration": iteration,
        "ci_cd_passed": passed,
        "iteration_history": new_history,
        "raw_test_output": test_output,
        "junit_xml_path": junit_xml_path,
        "ruff_diagnostics": ruff_diagnostics,
        "ruff_ran": ruff_ran,
        "mypy_output": mypy_output,
        "sandbox_dir": str(sandbox_dir),
    }
