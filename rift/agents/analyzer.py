"""
RepoAnalyzerAgent - Clones repository, initializes git branch, and discovers source/test files.
"""

import os
import re
import shutil
import logging
import tempfile
import subprocess
from pathlib import Path
from typing import Dict, Any, List, Optional

from rift.state import AgentState
from rift.ci_parser import is_excluded_path, parse_ci_plan
from rift.events import emit_event, sanitize_sensitive_data
from rift.utils import (
    build_github_auth_git_args,
    check_gh_available,
    check_gh_authenticated,
    check_push_permission,
    fork_repo,
    get_repo_info,
)

logger = logging.getLogger("rift.agents.analyzer")


def _resolve_branch_name(state: AgentState, team_name: str, leader_name: str) -> str:
    branch_mode = (state.get("branch_mode") or os.environ.get("BRANCH_MODE") or "per_run").strip()
    if branch_mode == "hackathon":
        return f"{team_name}_{leader_name}_AI_Fix"
    run_slug = re.sub(r"[^a-zA-Z0-9]", "", str(state.get("run_id") or ""))[:8] or "local"
    return f"rift/fix-{run_slug}"


def _run_cmd(cmd: List[str], cwd: Optional[Path] = None, timeout: int = 120) -> subprocess.CompletedProcess:
    """Execute a shell command with git safety flags."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "/usr/bin/true" if os.path.exists("/usr/bin/true") else "/bin/true"
    env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o ConnectTimeout=30"

    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env
        )
    except Exception as e:
        logger.error(f"Command {' '.join(cmd)} failed: {e}")
        return subprocess.CompletedProcess(cmd, -1, "", str(e))


def repo_analyzer_agent(state: AgentState) -> Dict[str, Any]:
    """Agent node that clones the repository and discovers project files."""
    logger.info("--- [RepoAnalyzerAgent] Starting repository analysis ---")

    repo_url = state["repo_url"]
    team_name = re.sub(r'[^A-Z0-9_]', '', re.sub(r'\s+', '_', state["team_name"].strip().upper()))
    leader_name = re.sub(r'[^A-Z0-9_]', '', re.sub(r'\s+', '_', state["leader_name"].strip().upper()))
    branch_name = _resolve_branch_name(state, team_name, leader_name)
    token = state.get("token") or os.environ.get("GITHUB_TOKEN", "")

    # Allocate clean per-run workspace directory
    target_path = state.get("workspace_dir") or state.get("clone_path")
    clone_dir = Path(target_path) if target_path else Path(tempfile.mkdtemp(prefix="rift_repo_"))
    if clone_dir.exists():
        shutil.rmtree(clone_dir, ignore_errors=True)
    clone_dir.mkdir(parents=True, exist_ok=True)

    emit_event("STAGE_STARTED", state=state, stage="analyze_repo", branch_name=branch_name)

    clone_url = repo_url
    forked_url = None
    fork_owner = None
    default_branch = "main"

    if not token and "github.com" in repo_url:
        if check_gh_available() and check_gh_authenticated():
            token_res = _run_cmd(["gh", "auth", "token"])
            if token_res.returncode == 0 and token_res.stdout.strip():
                token = token_res.stdout.strip()
                logger.info("Retrieved GitHub token from gh CLI")

    if token and "github.com" in repo_url:
        can_push, upstream_default = check_push_permission(repo_url, token)
        if upstream_default:
            default_branch = upstream_default
        if not can_push:
            fork_res = fork_repo(repo_url, token)
            if fork_res:
                clone_url = fork_res
                forked_url = fork_res
                fork_owner = get_repo_info(fork_res).get("owner") or None
                logger.info(f"Using forked repository: {clone_url}")

    auth_git_args = build_github_auth_git_args(token) if (token and "github.com" in clone_url) else []
    logger.info(f"Cloning {clone_url} into {clone_dir}")

    clone_cmd = ["git", *auth_git_args, "clone", "--depth=50", clone_url, str(clone_dir)]
    clone_res = _run_cmd(clone_cmd)
    if clone_res.returncode != 0 or not any(clone_dir.iterdir()):
        safe_err = sanitize_sensitive_data(clone_res.stderr or clone_res.stdout, token=token)[:300]
        raise RuntimeError(f"Git clone failed (exit code {clone_res.returncode}): {safe_err}")

    # Detect actual default branch from origin/HEAD when API check didn't run
    if default_branch == "main":
        head_ref_res = _run_cmd(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=clone_dir)
        if head_ref_res.returncode == 0 and "/" in head_ref_res.stdout:
            default_branch = head_ref_res.stdout.strip().split("/", 1)[1]

    # Check out exact failing head SHA if triggered by webhook
    head_sha = state.get("head_sha")
    if head_sha:
        _run_cmd(["git", *auth_git_args, "fetch", "--depth=50", "origin", head_sha], cwd=clone_dir)
        sha_res = _run_cmd(["git", "checkout", head_sha], cwd=clone_dir)
        if sha_res.returncode != 0:
            raise RuntimeError(f"Failed to checkout target commit {head_sha}: {sha_res.stderr or sha_res.stdout}")

    # Checkout target healing branch
    logger.info(f"Checking out branch: {branch_name}")
    checkout_res = _run_cmd(["git", "checkout", "-b", branch_name], cwd=clone_dir)
    if checkout_res.returncode != 0:
        raise RuntimeError(
            f"Git branch checkout failed for '{branch_name}': {checkout_res.stderr or checkout_res.stdout}"
        )

    # Discover source and test files (using exact Path.parts exclusion)
    source_files = []
    test_files = []
    for p in clone_dir.rglob("*.py"):
        rel_path = p.relative_to(clone_dir)
        if is_excluded_path(rel_path):
            continue
        rel_str = str(rel_path).replace("\\", "/")
        is_in_test_dir = bool(set(rel_path.parts[:-1]).intersection({"tests", "test"}))
        is_test_name = (
            p.name.startswith("test_")
            or p.name.endswith("_test.py")
            or p.name == "test.py"
        )
        if is_test_name or (is_in_test_dir and p.name != "conftest.py"):
            test_files.append(rel_str)
        else:
            source_files.append(rel_str)

    ci_plan = parse_ci_plan(clone_dir)
    logger.info(
        f"Discovered {len(source_files)} source files, {len(test_files)} test files "
        f"(ci_source={ci_plan['source']}, workflows={len(ci_plan['workflows'])})"
    )

    return {
        "team_name": team_name,
        "leader_name": leader_name,
        "branch_name": branch_name,
        "default_branch": default_branch,
        "token": token,
        "clone_path": str(clone_dir),
        "forked_repo_url": forked_url,
        "fork_owner": fork_owner,
        "source_files": source_files,
        "test_files": test_files,
        "ci_plan": ci_plan,
        "current_iteration": 0,
        "max_iterations": state.get("max_iterations") or 5,
        "iteration_history": [],
        "detected_errors": [],
        "fixes_applied": [],
        "ci_cd_passed": False
    }
