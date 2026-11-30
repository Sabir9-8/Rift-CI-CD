"""
FailureClassifierAgent - Classifies structured failures from JUnit XML, pytest
short/traceback outputs, ruff JSON diagnostics, mypy diagnostics, and syntax scans
into the 6 canonical RIFT bug types.
"""

import re
import ast
import io
import logging
import tokenize
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, Any, List, Optional

from rift.state import AgentState
from rift.events import emit_event

logger = logging.getLogger("rift.agents.classifier")

BUG_TYPES = ["LINTING", "SYNTAX", "LOGIC", "TYPE_ERROR", "IMPORT", "INDENTATION"]

_SITE_PACKAGE_MARKERS = ("site-packages", "dist-packages", "/lib/python", "\\lib\\python", "pytest", "_pytest", "pluggy")


def format_expected_dashboard_output(bug_type: str, file_path: str, line_no: int, fix_action: str) -> str:
    """Format diagnostic string for dashboard display."""
    clean_file = file_path.replace("\\", "/")
    return f"{bug_type} error in {clean_file} line {line_no} → Fix: {fix_action}"


def _get_heuristic_fix_action(msg: str, bug_type: str) -> str:
    m = msg.lower()
    if "imported but unused" in m or "unused import" in m or "f401" in m:
        return "remove the import statement"
    if "missing colon" in m or ("syntaxerror" in m and "colon" in m):
        return "add the colon at the correct position"
    if "cannot assign" in m or "assignment" in m or "==" in m:
        return "replace assignment = with comparison =="
    if "indentationerror" in m or "unexpected indent" in m or "taberror" in m:
        return "fix indentation to use consistent 4 spaces"
    if "typeerror" in m or "cannot concatenate" in m or "unsupported operand" in m or bug_type == "TYPE_ERROR":
        return "fix incompatible operand or argument types"
    if "zerodivisionerror" in m or "division by zero" in m:
        return "add check for zero divisor"
    if bug_type == "IMPORT":
        return "install missing module or fix import path"
    if bug_type == "SYNTAX":
        return "correct the syntax error"
    return "review and fix the logic bug"


def _map_exception_to_bug_type(text: str) -> str:
    t = text.lower()
    if "indentationerror" in t or "taberror" in t or "unexpected indent" in t:
        return "INDENTATION"
    if "syntaxerror" in t:
        return "SYNTAX"
    if "modulenotfounderror" in t or "importerror" in t or "no module named" in t:
        return "IMPORT"
    if "typeerror" in t:
        return "TYPE_ERROR"
    return "LOGIC"


def _map_ruff_code_to_bug_type(code: str, msg: str) -> str:
    c = code.upper()
    if c.startswith("E9") or "syntaxerror" in msg.lower():
        return "SYNTAX"
    if c.startswith("E1") or "indentation" in msg.lower():
        return "INDENTATION"
    return "LINTING"


def _normalize_repo_path(raw_path: str, clone_path: Path) -> Optional[str]:
    """Normalize a path to clone-relative POSIX path; return None for external site-packages."""
    if not raw_path:
        return None
    normalized = raw_path.strip().replace("\\", "/")
    if any(marker in normalized for marker in _SITE_PACKAGE_MARKERS):
        # Allow paths inside the cloned repository even if repo name contains words like pytest
        try:
            rel = Path(raw_path).resolve().relative_to(clone_path.resolve())
            return str(rel).replace("\\", "/")
        except Exception:
            return None

    clone_str = str(clone_path).replace("\\", "/").rstrip("/")
    if normalized.startswith(clone_str + "/"):
        return normalized[len(clone_str) + 1 :]
    try:
        candidate = Path(raw_path)
        if candidate.is_absolute():
            return str(candidate.resolve().relative_to(clone_path.resolve())).replace("\\", "/")
    except Exception:
        pass
    return normalized.lstrip("./")


def _extract_repo_frames(traceback_text: str, clone_path: Path) -> List[tuple[str, int]]:
    """Extract ordered (rel_file, line_no) tuples pointing to files inside the cloned repository."""
    frames: List[tuple[str, int]] = []
    for pat in (
        re.compile(r'File\s+"([^"]+\.py)",\s*line\s+(\d+)'),
        re.compile(r'^([^\s:]+\.py):(\d+):', re.MULTILINE),
    ):
        for match in pat.finditer(traceback_text):
            rel = _normalize_repo_path(match.group(1), clone_path)
            if rel and (clone_path / rel).exists():
                frames.append((rel, int(match.group(2))))
    return frames


def _parse_junit_xml(junit_xml_path: Optional[str], clone_path: Path) -> List[Dict[str, Any]]:
    """Parse structured test failures and tracebacks from pytest JUnit XML output."""
    if not junit_xml_path or not Path(junit_xml_path).exists():
        return []
    try:
        tree = ET.parse(junit_xml_path)
    except Exception as exc:
        logger.warning(f"Failed to parse JUnit XML {junit_xml_path}: {exc}")
        return []

    findings: List[Dict[str, Any]] = []
    root = tree.getroot()
    for tc in root.iter("testcase"):
        test_name = tc.attrib.get("name", "")
        classname = tc.attrib.get("classname", "")
        for tag in ("failure", "error"):
            node = tc.find(tag)
            if node is None:
                continue
            err_msg = (node.attrib.get("message") or "").strip()
            err_type = (node.attrib.get("type") or "").strip()
            tb_text = (node.text or "").strip()
            combined = f"{err_type}: {err_msg}\n{tb_text}".strip()

            frames = _extract_repo_frames(tb_text, clone_path)
            # Prefer non-test source frames near the bottom of the traceback when available
            non_test_frames = [
                f for f in frames if not (Path(f[0]).name.startswith("test_") or "/tests/" in f[0])
            ]
            target_file, target_line = (
                non_test_frames[-1]
                if non_test_frames
                else (frames[-1] if frames else (classname.replace(".", "/") + ".py", 1))
            )

            test_file = frames[0][0] if frames else None
            btype = _map_exception_to_bug_type(combined)
            summary_msg = f"{err_type}: {err_msg}" if err_type and err_type not in err_msg else (err_msg or err_type or "Test failure")

            findings.append({
                "file": target_file,
                "line": target_line,
                "message": summary_msg[:300],
                "bug_type": btype,
                "traceback": tb_text[:3000],
                "test_name": test_name,
                "test_file": test_file,
                "rule_code": err_type or None,
            })

    return findings


def _parse_mypy_output(mypy_output: str, clone_path: Path) -> List[Dict[str, Any]]:
    """Parse mypy diagnostic lines (`path/file.py:line: error: msg [code]`)."""
    findings: List[Dict[str, Any]] = []
    pattern = re.compile(r"^(.+?\.py):(\d+):(?:\d+:)?\s*error:\s*(.+?)(?:\s+\[([a-z0-9-]+)\])?$")
    for line in mypy_output.splitlines():
        m = pattern.match(line.strip())
        if not m:
            continue
        rel = _normalize_repo_path(m.group(1), clone_path)
        if not rel:
            continue
        lno = int(m.group(2))
        msg = m.group(3).strip()
        code = (m.group(4) or "").lower()
        if "import" in code:
            btype = "IMPORT"
        elif "syntax" in code:
            btype = "SYNTAX"
        else:
            btype = "TYPE_ERROR"
        findings.append({
            "file": rel,
            "line": lno,
            "message": f"mypy[{code}]: {msg}" if code else f"mypy: {msg}",
            "bug_type": btype,
            "rule_code": code or "mypy",
        })
    return findings


def _ast_preserved_imports(tree: ast.AST) -> set[str]:
    """Identify imports re-exported in __all__ or guarded under `if TYPE_CHECKING:`."""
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


def failure_classifier_agent(state: AgentState) -> Dict[str, Any]:
    """Agent node classifying failures from JUnit XML, pytest, ruff, mypy, and syntax checks."""
    logger.info("--- [FailureClassifierAgent] Classifying detected failures ---")

    clone_path = Path(state["clone_path"])
    raw_output = state.get("raw_test_output", "")
    junit_xml_path = state.get("junit_xml_path")
    ruff_diagnostics = state.get("ruff_diagnostics") or []
    ruff_ran = bool(state.get("ruff_ran", False))
    mypy_output = state.get("mypy_output") or ""
    all_files = state.get("source_files", []) + state.get("test_files", [])

    detected: List[Dict[str, Any]] = []

    def add_issue(
        rel_file: str,
        line: int,
        msg: str,
        btype: str,
        fix_action: Optional[str] = None,
        traceback_text: str = "",
        test_name: str = "",
        test_file: Optional[str] = None,
        rule_code: Optional[str] = None,
    ) -> None:
        rel_clean = rel_file.replace("\\", "/")
        if any(d["file"] == rel_clean and d["line"] == line and d["bug_type"] == btype for d in detected):
            return
        action = fix_action or _get_heuristic_fix_action(msg, btype)
        expected_str = format_expected_dashboard_output(btype, rel_clean, line, action)
        detected.append({
            "file": rel_clean,
            "line": line,
            "message": msg[:300],
            "bug_type": btype,
            "fix_action": action,
            "expected_dashboard_output": expected_str,
            "traceback": traceback_text,
            "test_name": test_name,
            "test_file": test_file,
            "rule_code": rule_code,
        })
        logger.info(f"Classified: {expected_str}")

    # 1. JUnit XML structured failures
    for jf in _parse_junit_xml(junit_xml_path, clone_path):
        add_issue(
            jf["file"],
            jf["line"],
            jf["message"],
            jf["bug_type"],
            traceback_text=jf.get("traceback", ""),
            test_name=jf.get("test_name", ""),
            test_file=jf.get("test_file"),
            rule_code=jf.get("rule_code"),
        )

    # 2. Pytest short output & standard Python tracebacks
    if raw_output:
        for m in re.finditer(
            r'File\s+"([^"]+\.py)",\s*line\s+(\d+)(?:,\s*in\s+\w+)?\n\s*(?:[^\n]+\n)?\s*([A-Za-z]+Error:[^\n]+)',
            raw_output,
        ):
            rel = _normalize_repo_path(m.group(1), clone_path)
            if rel:
                err = m.group(3).strip()
                add_issue(rel, int(m.group(2)), err, _map_exception_to_bug_type(err))

        # Pytest `--tb=short` pattern: `src/app.py:14: ZeroDivisionError: division by zero`
        for m in re.finditer(
            r"^([^\s:]+\.py):(\d+):\s*(?:in\s+\S+\s*\n(?:[^\n]*\n)*?\s*E\s+)?([A-Za-z_]*Error[^\n]*)$",
            raw_output,
            re.MULTILINE,
        ):
            rel = _normalize_repo_path(m.group(1), clone_path)
            if rel:
                err = m.group(3).strip()
                add_issue(rel, int(m.group(2)), err, _map_exception_to_bug_type(err))

    # 3. Ruff JSON diagnostics
    for rd in ruff_diagnostics:
        code = rd.get("code", "")
        msg = rd.get("message", "")
        btype = _map_ruff_code_to_bug_type(code, msg)
        full_msg = f"{code}: {msg}" if code else msg
        add_issue(
            rd["file"],
            int(rd.get("line") or 1),
            full_msg,
            btype,
            rule_code=code,
        )

    # 4. Mypy diagnostics
    if mypy_output:
        for md in _parse_mypy_output(mypy_output, clone_path):
            add_issue(
                md["file"],
                md["line"],
                md["message"],
                md["bug_type"],
                rule_code=md.get("rule_code"),
            )

    # 5. Tokenize / Compile syntax checks + scope-safe AST fallback if ruff did not run
    for rel_f in all_files:
        full_p = clone_path / rel_f
        if not full_p.exists():
            continue
        try:
            content = full_p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        file_lines = content.splitlines()
        try:
            list(tokenize.generate_tokens(io.StringIO(content).readline))
        except IndentationError as ie:
            add_issue(
                rel_f,
                ie.lineno or 1,
                f"IndentationError: {ie.msg}",
                "INDENTATION",
                "fix indentation to use consistent 4 spaces",
            )
        except tokenize.TokenError:
            pass

        try:
            compile(content, str(full_p), "exec")
        except IndentationError as ie:
            add_issue(
                rel_f,
                ie.lineno or 1,
                f"IndentationError: {ie.msg}",
                "INDENTATION",
                "fix indentation to use consistent 4 spaces",
            )
        except SyntaxError as se:
            msg = se.msg or "invalid syntax"
            lno = se.lineno or 1
            target_line = se.text or (file_lines[lno - 1] if 1 <= lno <= len(file_lines) else "")
            if re.search(r"^\s*(?:if|elif|while)\b", target_line) and re.search(
                r"(?<![=!<>:])=(?![=>])", target_line
            ):
                action = "replace assignment = with comparison =="
            elif "colon" in msg.lower() or (
                target_line
                and not target_line.strip().endswith(":")
                and re.search(r"^\s*(?:def|class|if|elif|else|for|while|try|except|finally|with)\b", target_line)
            ):
                action = "add the colon at the correct position"
            else:
                action = "correct the syntax error"
            add_issue(rel_f, lno, f"SyntaxError: {msg}", "SYNTAX", action)
            continue

        if not ruff_ran:
            try:
                tree = ast.parse(content, filename=str(full_p))
                preserved = _ast_preserved_imports(tree)
                imported_names: Dict[str, int] = {}
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            name = alias.asname or alias.name.split(".")[0]
                            if name not in preserved:
                                imported_names[name] = node.lineno
                    elif isinstance(node, ast.ImportFrom):
                        for alias in node.names:
                            if alias.name != "*":
                                name = alias.asname or alias.name
                                if name not in preserved:
                                    imported_names[name] = node.lineno

                used_identifiers = set()
                for node in ast.walk(tree):
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        continue
                    if isinstance(node, ast.Name):
                        used_identifiers.add(node.id)
                    elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                        used_identifiers.add(node.value.id)

                for name, lno in imported_names.items():
                    if name not in used_identifiers:
                        add_issue(
                            rel_f,
                            lno,
                            f"Unused import '{name}'",
                            "LINTING",
                            "remove the import statement",
                            rule_code="F401",
                        )
            except Exception:
                pass

    logger.info(f"Total classified issues for this iteration: {len(detected)}")

    emit_event(
        "ERROR_CLASSIFIED",
        state=state,
        iteration=state.get("current_iteration", 1),
        errors_count=len(detected),
    )

    update: Dict[str, Any] = {"detected_errors": detected}
    if state.get("initial_errors_count") is None:
        update["initial_errors_count"] = len(detected)
    return update
