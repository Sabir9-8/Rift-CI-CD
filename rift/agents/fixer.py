"""
CodeRepairAgent - Safe deterministic ruff fixes + multi-file LLM diff patching
with AST syntax and sandbox test-regression rollback gates.
"""

from __future__ import annotations

import ast
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from rift.events import emit_event, sanitize_sensitive_data
from rift.llm import PatchEdit, generate_llm_patches, pop_last_patch_diagnostics
from rift.sandbox import get_sandbox_driver
from rift.state import AgentState

logger = logging.getLogger("rift.agents.fixer")


def _run_git(cmd: List[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def _safe_repo_target(repo_root: Path, rel_path: str) -> Optional[Path]:
    """Resolve rel_path strictly inside repo_root to prevent path traversal."""
    try:
        root_resolved = repo_root.resolve()
        candidate = (root_resolved / rel_path).resolve()
        if candidate.is_relative_to(root_resolved) and candidate != root_resolved:
            return candidate
    except Exception:
        pass
    return None


def apply_patch_edits(repo_root: Path, edits: List[PatchEdit]) -> Tuple[bool, List[Path], str]:
    """
    Apply exact SEARCH/REPLACE edits atomically across one or more files.
    Rejects non-unique or missing search blocks without leaving partial writes.
    """
    if not edits:
        return False, [], "No patch edits provided"

    snapshots: Dict[Path, bytes] = {}
    pending_content: Dict[Path, str] = {}

    for edit in edits:
        target = _safe_repo_target(repo_root, edit.file)
        if target is None or not target.exists():
            return False, [], f"Target file not found or outside repo: {edit.file}"

        if target not in snapshots:
            raw_bytes = target.read_bytes()
            snapshots[target] = raw_bytes
            pending_content[target] = raw_bytes.decode("utf-8", errors="replace")

        current_text = pending_content[target]
        occurrences = current_text.count(edit.search)
        if occurrences != 1:
            return (
                False,
                [],
                f"Search block matched {occurrences} times in {edit.file} (expected 1)",
            )
        pending_content[target] = current_text.replace(edit.search, edit.replace, 1)

    written: List[Path] = []
    try:
        for path, new_text in pending_content.items():
            path.write_text(new_text, encoding="utf-8")
            written.append(path)
        return True, written, ""
    except Exception as exc:
        for path, orig in snapshots.items():
            path.write_bytes(orig)
        return False, [], str(exc)


def apply_unified_diff(repo_root: Path, diff_text: str) -> Tuple[bool, List[Path], str]:
    """Validate and apply a unified diff cleanly with `git apply --check`."""
    if not diff_text or not diff_text.strip():
        return False, [], "Empty diff"

    check = subprocess.run(
        ["git", "apply", "--check", "--whitespace=nowarn", "-"],
        cwd=repo_root,
        input=diff_text,
        capture_output=True,
        text=True,
    )
    if check.returncode != 0:
        return False, [], f"git apply --check failed: {check.stderr or check.stdout}"

    applied = subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        cwd=repo_root,
        input=diff_text,
        capture_output=True,
        text=True,
    )
    if applied.returncode != 0:
        return False, [], f"git apply failed: {applied.stderr or applied.stdout}"

    touched: List[Path] = []
    for m in re.finditer(r"^\+\+\+\s+(?:b/)?([^\s\t]+)", diff_text, re.MULTILINE):
        rel = m.group(1).strip()
        if rel == "/dev/null":
            continue
        target = _safe_repo_target(repo_root, rel)
        if target and target.exists() and target not in touched:
            touched.append(target)

    return True, touched, ""


def _validate_python_syntax(paths: List[Path]) -> Tuple[bool, str]:
    """Verify every modified .py file compiles cleanly with ast.parse."""
    for p in paths:
        if p.suffix != ".py" or not p.exists():
            continue
        try:
            source = p.read_text(encoding="utf-8", errors="replace")
            ast.parse(source, filename=str(p))
        except SyntaxError as exc:
            return False, f"SyntaxError in {p.name}:{exc.lineno}: {exc.msg}"
    return True, ""


def _count_pytest_failures(output: str) -> Optional[int]:
    """Extract failed + error test count from pytest summary output."""
    if not output:
        return None
    failed = 0
    found = False
    for pat in (r"(\d+)\s+failed", r"(\d+)\s+error"):
        m = re.search(pat, output)
        if m:
            failed += int(m.group(1))
            found = True
    if found:
        return failed
    if re.search(r"\d+\s+passed", output) and "FAILED" not in output:
        return 0
    return None


def _run_ruff_safe_fix(
    repo_root: Path,
    target_files: List[str],
    sandbox_dir: Optional[Path],
    driver_name: str,
) -> Tuple[bool, List[Path]]:
    """Run vetted `ruff check --fix` for safe unused-import/import-sort rules only."""
    bin_dir = "Scripts" if os.name == "nt" else "bin"
    has_ruff = bool(
        (sandbox_dir and (sandbox_dir / "venv" / bin_dir / "ruff").exists())
        or shutil.which("ruff")
    )
    if not has_ruff or not target_files:
        return False, []

    unique_files = sorted(set(target_files))
    snapshots: Dict[Path, bytes] = {}
    for rel in unique_files:
        target = _safe_repo_target(repo_root, rel)
        if target and target.exists():
            snapshots[target] = target.read_bytes()

    if not snapshots:
        return False, []

    driver = get_sandbox_driver(driver_name)
    effective_sandbox = sandbox_dir or (repo_root.parent / "sandbox")
    cmd = ["ruff", "check", "--fix", "--select", "F401,I001", *unique_files]
    driver.run_command(cmd, workspace=repo_root, sandbox_dir=effective_sandbox, timeout=60)

    modified: List[Path] = []
    for path, orig in snapshots.items():
        if path.exists() and path.read_bytes() != orig:
            modified.append(path)

    if not modified:
        return False, []

    syntax_ok, _ = _validate_python_syntax(modified)
    if not syntax_ok:
        for path, orig in snapshots.items():
            path.write_bytes(orig)
        return False, []

    return True, modified


def _snapshot_files(paths: List[Path]) -> Dict[Path, bytes]:
    return {p: p.read_bytes() for p in paths if p.exists()}


def _restore_snapshots(snapshots: Dict[Path, bytes]) -> None:
    for path, content in snapshots.items():
        path.write_bytes(content)


def code_repair_agent(state: AgentState) -> Dict[str, Any]:
    """
    Agent node that applies deterministic ruff fixes and LLM-generated multi-file
    patches with AST syntax + sandbox regression rollback gates.
    """
    logger.info("--- [CodeRepairAgent] Executing safe diff-based repairs ---")

    clone_path = Path(state["clone_path"])
    raw_errors = state.get("detected_errors", [])
    ci_plan = state.get("ci_plan") or {}
    driver_name = state.get("sandbox_driver") or os.environ.get("SANDBOX_DRIVER") or "local_venv"
    sandbox_dir = Path(state["sandbox_dir"]) if state.get("sandbox_dir") else None
    iteration = state.get("current_iteration", 1)

    openai_key = state.get("openai_key") or os.environ.get("OPENAI_API_KEY", "")
    gemini_key = state.get("gemini_key") or os.environ.get("GEMINI_API_KEY", "")
    groq_key = state.get("groq_key") or os.environ.get("GROQ_API_KEY", "")

    fixes_map: Dict[str, Dict[str, Any]] = {}
    for existing in state.get("fixes_applied", []):
        key = f"{existing.get('file')}:{existing.get('line_number')}:{existing.get('bug_type')}"
        fixes_map[key] = existing

    verified_modified_paths: Set[Path] = set()
    new_fixes_count = 0

    # 1. Deterministic safe lint auto-fixes via `ruff` for LINTING items
    lint_errors = [e for e in raw_errors if e.get("bug_type") == "LINTING"]
    lint_fixed_files: Set[str] = set()
    if lint_errors:
        lint_targets = [str(e["file"]) for e in lint_errors if e.get("file")]
        ruff_changed, ruff_paths = _run_ruff_safe_fix(
            clone_path, lint_targets, sandbox_dir, driver_name
        )
        if ruff_changed:
            verified_modified_paths.update(ruff_paths)
            for p in ruff_paths:
                lint_fixed_files.add(str(p.relative_to(clone_path)).replace("\\", "/"))

    # Baseline failure count for optional regression rollback gate
    baseline_failures = _count_pytest_failures(state.get("raw_test_output", ""))

    # 2. Process all detected issues
    for err in raw_errors:
        rel_file = str(err.get("file") or "").replace("\\", "/")
        line_no = int(err.get("line") or 1)
        btype = str(err.get("bug_type") or "LOGIC")
        fix_action = str(err.get("fix_action") or "apply repair")
        expected_str = str(err.get("expected_dashboard_output") or "")
        key = f"{rel_file}:{line_no}:{btype}"
        commit_msg = f"[AI-AGENT] Fix {btype} error in {rel_file} line {line_no}"

        def _scrub(text: Optional[str]) -> Optional[str]:
            if not text:
                return None
            return sanitize_sensitive_data(text, extra_secrets=[openai_key, gemini_key, groq_key])

        target_path = _safe_repo_target(clone_path, rel_file)
        if target_path is None or not target_path.exists():
            missing_reason = f"Target file not found or outside repository: {rel_file or '<empty>'}"
            logger.warning(f"Skipping {btype} issue at {rel_file}:{line_no}: {missing_reason}")
            fixes_map[key] = {
                "file": rel_file,
                "bug_type": btype,
                "line_number": line_no,
                "commit_message": commit_msg,
                "status": "Failed",
                "fix": fix_action,
                "expected_dashboard_output": expected_str,
                "provider_used": None,
                "skip_reason": missing_reason,
                "llm_error": None,
                "rollback_reason": None,
                "failure_reason": missing_reason,
            }
            continue

        status_flag = "Failed"
        provider_used: Optional[str] = None
        skip_reason: Optional[str] = None
        llm_error: Optional[str] = None
        rollback_reason: Optional[str] = None
        failure_reason: Optional[str] = None

        if btype == "LINTING" and rel_file in lint_fixed_files:
            status_flag = "Fixed"
            provider_used = "ruff"
            new_fixes_count += 1
        elif openai_key or gemini_key or groq_key:
            pop_last_patch_diagnostics()
            llm_kwargs: Dict[str, Any] = {
                "openai_key": openai_key,
                "gemini_key": gemini_key,
            }
            if groq_key:
                llm_kwargs["groq_key"] = groq_key
            edits, unified_diff = generate_llm_patches(err, clone_path, **llm_kwargs)
            llm_diag = pop_last_patch_diagnostics()
            provider_used = llm_diag.get("provider_used")
            llm_error = _scrub(llm_diag.get("llm_error"))
            skip_reason = _scrub(llm_diag.get("skip_reason"))

            # Snapshot candidate files before applying patch
            candidate_paths = [target_path]
            for ed in edits:
                edit_target = _safe_repo_target(clone_path, ed.file)
                if edit_target and edit_target not in candidate_paths:
                    candidate_paths.append(edit_target)
            if unified_diff:
                for m in re.finditer(r"^\+\+\+\s+(?:b/)?([^\s\t]+)", unified_diff, re.MULTILINE):
                    diff_target = _safe_repo_target(clone_path, m.group(1).strip())
                    if diff_target and diff_target not in candidate_paths:
                        candidate_paths.append(diff_target)

            pre_snapshots = _snapshot_files(candidate_paths)
            applied_ok = False
            touched_paths: List[Path] = []
            apply_err = ""

            if edits:
                applied_ok, touched_paths, apply_err = apply_patch_edits(clone_path, edits)
            elif unified_diff:
                applied_ok, touched_paths, apply_err = apply_unified_diff(clone_path, unified_diff)

            if applied_ok and touched_paths:
                syntax_ok, syntax_err = _validate_python_syntax(touched_paths)
                if not syntax_ok:
                    clean_syntax_err = _scrub(syntax_err) or "Python syntax check failed"
                    logger.warning(f"Rolling back patch due to syntax error: {clean_syntax_err}")
                    _restore_snapshots(pre_snapshots)
                    status_flag = "Rejected (Syntax Regression)"
                    rollback_reason = f"Syntax regression after patch: {clean_syntax_err}"
                    failure_reason = rollback_reason
                else:
                    # Regression test check when targeted test file & baseline are available
                    regressed = False
                    after_failures: Optional[int] = None
                    if (
                        baseline_failures is not None
                        and sandbox_dir is not None
                        and err.get("test_file")
                        and _safe_repo_target(clone_path, str(err["test_file"])) is not None
                    ):
                        driver = get_sandbox_driver(driver_name)
                        base_cmd = list(ci_plan.get("test_command") or ["pytest", "--tb=short", "-v"])
                        test_cmd = (
                            [base_cmd[0], str(err["test_file"]), "--tb=short", "-q"]
                            if base_cmd[0] == "pytest"
                            else base_cmd
                        )
                        check_res = driver.run_command(
                            test_cmd, workspace=clone_path, sandbox_dir=sandbox_dir, timeout=60
                        )
                        after_failures = _count_pytest_failures(
                            (check_res.stdout or "") + "\n" + (check_res.stderr or "")
                        )
                        if after_failures is not None and after_failures > baseline_failures:
                            regressed = True

                    if regressed:
                        logger.warning(f"Rolling back patch for {rel_file}:{line_no} (test regression)")
                        _restore_snapshots(pre_snapshots)
                        status_flag = "Rejected (Test Regression)"
                        rollback_reason = (
                            f"Test failures increased from {baseline_failures} to {after_failures}"
                        )
                        failure_reason = rollback_reason
                    else:
                        verified_modified_paths.update(touched_paths)
                        status_flag = "Fixed"
                        new_fixes_count += 1
            elif edits or unified_diff:
                clean_apply_err = _scrub(apply_err) or "Patch produced no modified files"
                logger.warning(f"Patch not applied for {rel_file}:{line_no}: {clean_apply_err}")
                failure_reason = clean_apply_err
            else:
                if not llm_error and not skip_reason:
                    llm_error = "LLM returned empty or unparseable patch output"
                failure_reason = llm_error or skip_reason
                logger.warning(
                    f"No patch generated for {rel_file}:{line_no} ({btype}): {failure_reason}"
                )
        else:
            skip_reason = "No LLM API key provided (GEMINI_API_KEY, GROQ_API_KEY, and OPENAI_API_KEY missing)"
            failure_reason = skip_reason
            logger.warning(f"Skipping repair for {rel_file}:{line_no} ({btype}): {skip_reason}")

        fixes_map[key] = {
            "file": rel_file,
            "bug_type": btype,
            "line_number": line_no,
            "commit_message": commit_msg,
            "status": status_flag,
            "fix": fix_action,
            "expected_dashboard_output": expected_str,
            "provider_used": provider_used,
            "skip_reason": skip_reason,
            "llm_error": llm_error,
            "rollback_reason": rollback_reason,
            "failure_reason": failure_reason,
        }

    # 3. Stage ONLY verified modified paths (never `git add .`)
    if verified_modified_paths:
        rel_staged = [
            str(p.relative_to(clone_path)).replace("\\", "/")
            for p in sorted(verified_modified_paths)
            if p.exists()
        ]
        if rel_staged:
            _run_git(["git", "add", "--", *rel_staged], cwd=clone_path)
            diff_check = _run_git(["git", "diff", "--staged", "--name-only"], cwd=clone_path)
            if diff_check.stdout.strip():
                commit_title = f"[AI-AGENT] Applied {new_fixes_count} verified fixes in iteration {iteration}"
                commit_res = _run_git(["git", "commit", "-m", commit_title], cwd=clone_path)
                if commit_res.returncode == 0:
                    logger.info(f"Committed changes: {commit_title}")
                else:
                    logger.warning(f"Git commit failed: {commit_res.stderr or commit_res.stdout}")
            else:
                logger.info("No staged diff changes to commit in this iteration.")
    else:
        logger.info("No verified modifications to commit in this iteration.")

    all_fixes = list(fixes_map.values())
    patch_diagnostics = [
        {
            "file": item.get("file"),
            "line_number": item.get("line_number"),
            "bug_type": item.get("bug_type"),
            "status": item.get("status"),
            "provider_used": item.get("provider_used"),
            "skip_reason": item.get("skip_reason"),
            "llm_error": item.get("llm_error"),
            "rollback_reason": item.get("rollback_reason"),
            "failure_reason": item.get("failure_reason"),
        }
        for item in all_fixes
        if item.get("status") != "Fixed"
    ]

    emit_event(
        "PATCH_APPLIED",
        state=state,
        iteration=iteration,
        fixes_count=new_fixes_count,
        failed_count=len(patch_diagnostics),
        diagnostics=patch_diagnostics[:10],
    )

    return {
        "fixes_applied": all_fixes,
    }
