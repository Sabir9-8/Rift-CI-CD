"""
CI & Project Manifest Discovery Parser.

Inspects `.github/workflows/*.y*ml`, `pyproject.toml`, `pytest.ini`, `setup.cfg`,
`tox.ini`, and `requirements*.txt` to determine the repository's real test,
lint, and type-check commands safely.
"""

from __future__ import annotations

import configparser
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import yaml  # type: ignore[import-not-found,import-untyped]
except ImportError:  # pragma: no cover - stdlib subset fallback used when PyYAML absent
    yaml = None

EXCLUDED_DIR_NAMES = frozenset({
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "node_modules",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".rift-venv",
})

_UNSAFE_SHELL_RE = re.compile(r"(?:&&|\|\||[;|`<>]|\$\()")
_ALLOWED_RUNNERS = frozenset({"pytest", "unittest", "ruff", "flake8", "mypy"})


def is_excluded_path(rel_path: Path) -> bool:
    """Return True if any parent directory in rel_path matches an excluded dir name."""
    return bool(set(rel_path.parts[:-1]).intersection(EXCLUDED_DIR_NAMES))


def _sanitize_runner_command(raw_line: str) -> Optional[List[str]]:
    """
    Parse a single workflow command line into a validated argv list if it invokes
    an allowlisted Python test/lint/typecheck runner without shell metacharacters.
    """
    stripped = raw_line.strip()
    if not stripped or stripped.startswith("#") or _UNSAFE_SHELL_RE.search(stripped):
        return None

    try:
        tokens = shlex.split(stripped)
    except ValueError:
        return None
    if not tokens:
        return None

    head = Path(tokens[0]).name
    if head in ("python", "python3") and len(tokens) >= 3 and tokens[1] == "-m":
        mod = tokens[2]
        if mod in _ALLOWED_RUNNERS:
            return ["python3", "-m", mod, *tokens[3:]]
        return None

    if head in _ALLOWED_RUNNERS:
        return [head, *tokens[1:]]

    return None


def _extract_workflow_commands_fallback(text: str) -> Dict[str, Any]:
    """Lightweight line-based GitHub Actions workflow extractor when PyYAML is absent."""
    run_lines: List[str] = []
    python_version: Optional[str] = None
    in_run_block = False
    run_indent = 0

    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()

        if in_run_block:
            if indent > run_indent:
                run_lines.append(stripped)
                continue
            in_run_block = False

        pv_match = re.match(r'^python-version:\s*["\']?([0-9.]+)["\']?', stripped)
        if pv_match and not python_version:
            python_version = pv_match.group(1)

        run_match = re.match(r"^(?:-\s*)?run:\s*(.*)$", stripped)
        if run_match:
            rhs = run_match.group(1).strip()
            if rhs in ("|", "|-", ">", ">-"):
                in_run_block = True
                run_indent = indent
            elif rhs:
                run_lines.append(rhs.strip("\"'"))

    return {"python_version": python_version, "run_lines": run_lines}


def _extract_workflow_commands_yaml(text: str) -> Dict[str, Any]:
    """Parse GitHub Actions YAML using yaml.safe_load."""
    assert yaml is not None
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        return {"python_version": None, "run_lines": []}

    run_lines: List[str] = []
    python_version: Optional[str] = None
    jobs = data.get("jobs") or {}
    if isinstance(jobs, dict):
        for job in jobs.values():
            if not isinstance(job, dict):
                continue
            steps = job.get("steps") or []
            if not isinstance(steps, list):
                continue
            for step in steps:
                if not isinstance(step, dict):
                    continue
                with_cfg = step.get("with")
                if isinstance(with_cfg, dict) and "python-version" in with_cfg and not python_version:
                    pv = with_cfg["python-version"]
                    if isinstance(pv, (str, int, float)):
                        python_version = str(pv)
                    elif isinstance(pv, list) and pv:
                        python_version = str(pv[0])
                run_val = step.get("run")
                if isinstance(run_val, str):
                    run_lines.extend(run_val.splitlines())

    return {"python_version": python_version, "run_lines": run_lines}


def _classify_workflow_commands(run_lines: List[str]) -> Dict[str, Optional[List[str]]]:
    test_cmd: Optional[List[str]] = None
    lint_cmd: Optional[List[str]] = None
    typecheck_cmd: Optional[List[str]] = None

    for line in run_lines:
        argv = _sanitize_runner_command(line)
        if not argv:
            continue
        tool = argv[2] if len(argv) >= 3 and argv[:2] == ["python3", "-m"] else argv[0]

        if tool in ("pytest", "unittest") and test_cmd is None:
            test_cmd = argv
        elif tool in ("ruff", "flake8") and lint_cmd is None:
            if tool == "ruff" and "--output-format" not in argv:
                lint_cmd = [*argv, "--output-format=json"]
            else:
                lint_cmd = argv
        elif tool == "mypy" and typecheck_cmd is None:
            typecheck_cmd = argv

    return {
        "test_command": test_cmd,
        "lint_command": lint_cmd,
        "typecheck_command": typecheck_cmd,
    }


def _parse_pyproject(repo_root: Path) -> Dict[str, Any]:
    """Extract pytest, ruff, and mypy config from pyproject.toml."""
    pyproject_path = repo_root / "pyproject.toml"
    info: Dict[str, Any] = {
        "has_pytest": False,
        "has_ruff": False,
        "has_mypy": False,
        "testpaths": [],
        "addopts": [],
    }
    if not pyproject_path.exists():
        return info

    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return info

    tool = data.get("tool") or {}
    if not isinstance(tool, dict):
        return info

    pytest_cfg = (tool.get("pytest") or {}).get("ini_options") or {}
    if isinstance(pytest_cfg, dict) and pytest_cfg:
        info["has_pytest"] = True
        tp = pytest_cfg.get("testpaths")
        if isinstance(tp, list):
            info["testpaths"] = [str(p) for p in tp if isinstance(p, str)]
        elif isinstance(tp, str):
            info["testpaths"] = [tp]

        addopts = pytest_cfg.get("addopts")
        if isinstance(addopts, str) and not _UNSAFE_SHELL_RE.search(addopts):
            info["addopts"] = shlex.split(addopts)
        elif isinstance(addopts, list):
            info["addopts"] = [str(a) for a in addopts]

    if "ruff" in tool:
        info["has_ruff"] = True
    if "mypy" in tool:
        info["has_mypy"] = True

    return info


def _parse_ini_configs(repo_root: Path) -> Dict[str, Any]:
    """Inspect pytest.ini, setup.cfg, tox.ini, and mypy.ini."""
    info: Dict[str, Any] = {"has_pytest": False, "has_mypy": False, "addopts": []}
    for filename in ("pytest.ini", "setup.cfg", "tox.ini"):
        cfg_path = repo_root / filename
        if not cfg_path.exists():
            continue
        parser = configparser.ConfigParser()
        try:
            parser.read(cfg_path, encoding="utf-8")
        except Exception:
            continue

        for sec in ("pytest", "tool:pytest"):
            if parser.has_section(sec):
                info["has_pytest"] = True
                addopts = parser.get(sec, "addopts", fallback="").strip()
                if addopts and not _UNSAFE_SHELL_RE.search(addopts):
                    info["addopts"] = shlex.split(addopts)

    if (repo_root / "mypy.ini").exists():
        info["has_mypy"] = True
    else:
        setup_cfg = repo_root / "setup.cfg"
        if setup_cfg.exists():
            parser = configparser.ConfigParser()
            try:
                parser.read(setup_cfg, encoding="utf-8")
                if parser.has_section("mypy"):
                    info["has_mypy"] = True
            except Exception:
                pass

    return info


def parse_ci_plan(repo_root: Path) -> Dict[str, Any]:
    """Discover real CI workflow and manifest settings for the cloned repository."""
    manifests = [
        name
        for name in (
            "pyproject.toml",
            "pytest.ini",
            "setup.cfg",
            "tox.ini",
            "mypy.ini",
            "setup.py",
            "requirements.txt",
            "requirements-dev.txt",
            "requirements-test.txt",
        )
        if (repo_root / name).exists()
    ]

    workflows_dir = repo_root / ".github" / "workflows"
    workflow_files: List[str] = []
    parsed_wf: Dict[str, Any] = {
        "python_version": None,
        "test_command": None,
        "lint_command": None,
        "typecheck_command": None,
    }

    if workflows_dir.is_dir():
        for wf in sorted(list(workflows_dir.glob("*.yml")) + list(workflows_dir.glob("*.yaml"))):
            workflow_files.append(str(wf.relative_to(repo_root)))
            try:
                text = wf.read_text(encoding="utf-8", errors="replace")
                extracted = (
                    _extract_workflow_commands_yaml(text)
                    if yaml is not None
                    else _extract_workflow_commands_fallback(text)
                )
            except Exception:
                extracted = _extract_workflow_commands_fallback(text)

            cmds = _classify_workflow_commands(extracted.get("run_lines", []))
            if extracted.get("python_version") and not parsed_wf["python_version"]:
                parsed_wf["python_version"] = extracted["python_version"]
            for key in ("test_command", "lint_command", "typecheck_command"):
                if cmds[key] and not parsed_wf[key]:
                    parsed_wf[key] = cmds[key]

    pyproject_info = _parse_pyproject(repo_root)
    ini_info = _parse_ini_configs(repo_root)

    source = "default"
    test_command: List[str] = ["pytest", "--tb=short", "-v"]
    if parsed_wf["test_command"]:
        test_command = list(parsed_wf["test_command"])
        source = "github_workflow"
    elif pyproject_info["has_pytest"]:
        source = "pyproject"
        if pyproject_info["testpaths"]:
            test_command = ["pytest", *pyproject_info["testpaths"], "--tb=short", "-v"]
    elif ini_info["has_pytest"]:
        source = "pytest_ini"

    lint_command: Optional[List[str]] = parsed_wf["lint_command"]
    if lint_command is None:
        if pyproject_info["has_ruff"] or (repo_root / "ruff.toml").exists() or (repo_root / ".ruff.toml").exists():
            lint_command = ["ruff", "check", ".", "--output-format=json"]
        else:
            # Safe core static/syntax check via ruff without imposing opinionated formatting rules
            lint_command = ["ruff", "check", ".", "--select=E9,F401,F811,F821,F841", "--output-format=json"]

    typecheck_command: Optional[List[str]] = parsed_wf["typecheck_command"]
    if typecheck_command is None and (pyproject_info["has_mypy"] or ini_info["has_mypy"]):
        typecheck_command = ["mypy", "--show-error-codes", "--no-error-summary", "."]

    return {
        "test_command": test_command,
        "lint_command": lint_command,
        "typecheck_command": typecheck_command,
        "python_version": parsed_wf["python_version"],
        "manifests": manifests,
        "workflows": workflow_files,
        "source": source,
    }
