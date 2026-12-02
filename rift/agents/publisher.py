"""
GitPublishAgent - Policy-gated branch push, PR publication, scoring, and per-run results.json.
"""

import os
import json
import time
import logging
import subprocess
from pathlib import Path
from typing import Dict, Any, List, Optional

from rift.state import AgentState
from rift.events import emit_event, sanitize_sensitive_data
from rift.utils import (
    build_github_auth_git_args,
    check_gh_available,
    check_gh_authenticated,
    create_pr_with_gh,
    get_repo_info,
)

logger = logging.getLogger("rift.agents.publisher")

ROOT_DIR = Path(__file__).resolve().parent.parent.parent


def _run_cmd(cmd: List[str], cwd: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "/usr/bin/true" if os.path.exists("/usr/bin/true") else "/bin/true"
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env)


def calculate_score(total_time_seconds: float, total_commits: int, ci_cd_passed: bool) -> Dict[str, Any]:
    """Calculate RIFT score breakdown."""
    base_score = 100
    speed_bonus = 10 if (total_time_seconds < 300 and ci_cd_passed) else 0
    over_commits = max(0, total_commits - 20)
    efficiency_penalty = over_commits * 2

    final_score = max(0, base_score + speed_bonus - efficiency_penalty) if ci_cd_passed else 0

    return {
        "base_score": base_score,
        "speed_bonus": speed_bonus,
        "efficiency_penalty": efficiency_penalty,
        "final_score": final_score,
    }


def _has_new_commits(clone_path: Path, base_branch: str) -> bool:
    """Verify HEAD has at least one commit ahead of base_branch before push/PR."""
    ref_check = _run_cmd(["git", "rev-parse", "--verify", f"origin/{base_branch}"], cwd=clone_path)
    if ref_check.returncode == 0:
        ahead_res = _run_cmd(
            ["git", "rev-list", "--count", f"origin/{base_branch}..HEAD"], cwd=clone_path
        )
        if ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit():
            return int(ahead_res.stdout.strip()) > 0

    # Local/single-branch fallback: look for agent commits or >1 commits on HEAD
    log_res = _run_cmd(["git", "log", "--format=%s", "-n", "10"], cwd=clone_path)
    if log_res.returncode == 0 and "[AI-AGENT]" in log_res.stdout:
        return True
    total_res = _run_cmd(["git", "rev-list", "--count", "HEAD"], cwd=clone_path)
    return total_res.returncode == 0 and total_res.stdout.strip().isdigit() and int(total_res.stdout.strip()) > 1


def git_publish_agent(state: AgentState) -> Dict[str, Any]:
    """Agent node enforcing pr_policy, ephemeral git auth push, PR creation, and results.json."""
    logger.info("--- [GitPublishAgent] Finalizing run and enforcing PR policy ---")

    clone_path = Path(state["clone_path"])
    branch_name = state["branch_name"]
    base_branch = state.get("default_branch") or "main"
    pr_policy = (state.get("pr_policy") or os.environ.get("PR_POLICY") or "strict").strip()
    branch_mode = (state.get("branch_mode") or os.environ.get("BRANCH_MODE") or "per_run").strip()
    token = (state.get("token") or os.environ.get("GITHUB_TOKEN", "")).strip()
    repo_url = state["repo_url"]
    ci_cd_passed = bool(state.get("ci_cd_passed", False))
    fixes_applied = state.get("fixes_applied", [])
    history = state.get("iteration_history", [])

    # Ensure git author metadata (used if any local git ops remain)
    _run_cmd(["git", "config", "user.name", f"{state['leader_name']} (AI Agent)"], cwd=clone_path)
    _run_cmd(["git", "config", "user.email", "ai-agent@rift.bot"], cwd=clone_path)

    commit_count_res = _run_cmd(["git", "rev-list", "--count", "HEAD"], cwd=clone_path)
    total_commits = (
        int(commit_count_res.stdout.strip())
        if commit_count_res.returncode == 0 and commit_count_res.stdout.strip().isdigit()
        else len(history)
    )

    start_mono = state.get("start_monotonic")
    if start_mono is not None:
        total_time = round(max(0.0, time.monotonic() - float(start_mono)), 2)
    else:
        total_time = round(float(state.get("total_time_seconds") or 0.0), 2)
    score_breakdown = calculate_score(total_time, total_commits, ci_cd_passed)

    has_commits = _has_new_commits(clone_path, base_branch)
    should_publish = False
    is_draft = False
    skip_reason: Optional[str] = None

    if not has_commits:
        skip_reason = "no new commits ahead of base branch"
    elif ci_cd_passed:
        should_publish = True
    elif pr_policy == "draft_on_fail":
        should_publish = True
        is_draft = True
    else:
        skip_reason = "strict pr_policy: CI/CD checks did not pass"

    push_success = False
    pr_number: Optional[int] = None
    pr_url: Optional[str] = None

    if not should_publish:
        logger.info(f"Skipping push and PR creation ({skip_reason}).")
    else:
        logger.info(f"Pushing branch {branch_name} using ephemeral credentials (no .git/config write)...")
        _run_cmd(["git", "config", "http.lowSpeedLimit", "1"], cwd=clone_path)
        _run_cmd(["git", "config", "http.lowSpeedTime", "30"], cwd=clone_path)

        auth_args = build_github_auth_git_args(token) if (token and "github.com" in repo_url) else []
        push_cmd = ["git", *auth_args, "push", "-u", "origin", branch_name]
        if branch_mode == "hackathon" and os.environ.get("ALLOW_HACKATHON_FORCE_PUSH") == "true":
            push_cmd.append("--force-with-lease")

        push_res = _run_cmd(push_cmd, cwd=clone_path)
        if push_res.returncode == 0:
            push_success = True
            logger.info(f"Successfully pushed branch: {branch_name}")
        else:
            safe_err = sanitize_sensitive_data(push_res.stderr or push_res.stdout, token=token)
            logger.warning(f"Git push failed: {safe_err[:300]}")

    if should_publish and push_success:
        prefix = "[DRAFT - Unverified] " if is_draft else ""
        pr_title = f"{prefix}[AI Fix] {branch_name}"
        summary_lines = "\n".join(
            f"- **{f.get('bug_type')}** (`{f.get('file')}:{f.get('line_number')}`): {f.get('fix')} [{f.get('status')}]"
            for f in fixes_applied
        )
        pr_body = (
            f"## Rift Autonomous Remediation Summary\n"
            f"**CI/CD Status:** {'PASSED' if ci_cd_passed else 'FAILED (Draft)'}\n"
            f"**PR Policy:** `{pr_policy}` | **Branch Mode:** `{branch_mode}`\n"
            f"**Iterations:** {state.get('current_iteration', 1)}/{state.get('max_iterations', 5)}\n"
            f"**Fixes Verified:** {len([f for f in fixes_applied if f.get('status') == 'Fixed'])}\n\n"
            f"### Remediation Log\n{summary_lines or '_No edits applied._'}\n\n---\n"
            f"*Generated by Rift Autonomous CI/CD Remediation Agent*"
        )

        if token:
            try:
                from github import Github  # type: ignore[import-not-found]

                g = Github(token, timeout=25)
                info = get_repo_info(repo_url)
                if info["owner"] and info["repo"]:
                    repo = g.get_repo(f"{info['owner']}/{info['repo']}")
                    default_branch = repo.default_branch or base_branch
                    head_owner = state.get("fork_owner") or (g.get_user().login if state.get("forked_repo_url") else None)
                    head_ref = f"{head_owner}:{branch_name}" if head_owner else branch_name
                    try:
                        pr = repo.create_pull(
                            title=pr_title,
                            body=pr_body,
                            head=head_ref,
                            base=default_branch,
                            draft=is_draft,
                        )
                        pr_number = pr.number
                        pr_url = getattr(pr, "html_url", None)
                        logger.info(f"Created Pull Request #{pr_number} (draft={is_draft})")
                    except Exception as pr_err:
                        if "already exists" in str(pr_err).lower():
                            for p in repo.get_pulls(state="open"):
                                if p.head.ref == branch_name:
                                    pr_number = p.number
                                    pr_url = getattr(p, "html_url", None)
                                    break
                        else:
                            logger.warning(f"PyGithub create_pull failed: {pr_err}")
            except Exception as exc:
                logger.warning(f"PyGithub initialization failed: {exc}")

        if not pr_number and check_gh_available() and check_gh_authenticated():
            pr_number = create_pr_with_gh(
                repo_url,
                branch_name,
                pr_title,
                pr_body,
                base_branch=base_branch,
                head_owner=state.get("fork_owner"),
                draft=is_draft,
            )

        if pr_number and not pr_url:
            clean_repo = repo_url.rstrip("/").removesuffix(".git")
            pr_url = f"{clean_repo}/pull/{pr_number}"

        if pr_number:
            emit_event(
                "PR_CREATED",
                state=state,
                pr_number=pr_number,
                pr_url=pr_url,
                branch_name=branch_name,
                draft=is_draft,
            )

    errors_detected_count = (
        state.get("initial_errors_count")
        if state.get("initial_errors_count") is not None
        else len(state.get("detected_errors", []))
    )

    diagnostic_summary: List[str] = []
    for fix_item in fixes_applied:
        if fix_item.get("status") == "Fixed":
            continue
        reason = (
            fix_item.get("failure_reason")
            or fix_item.get("llm_error")
            or fix_item.get("rollback_reason")
            or fix_item.get("skip_reason")
        )
        if reason:
            clean_reason = sanitize_sensitive_data(str(reason), token=token)
            if clean_reason not in diagnostic_summary:
                diagnostic_summary.append(clean_reason)

    results_payload = {
        "run_id": state.get("run_id"),
        "success": ci_cd_passed,
        "repository_url": repo_url,
        "team_name": state["team_name"],
        "leader_name": state["leader_name"],
        "branch_name": branch_name,
        "branch_mode": branch_mode,
        "pr_policy": pr_policy,
        "pr_skipped_reason": skip_reason,
        "final_status": "PASSED" if ci_cd_passed else "FAILED",
        "total_time_seconds": round(total_time, 2),
        "errors_detected": errors_detected_count,
        "total_failures_detected": errors_detected_count,
        "fixes_applied": len([f for f in fixes_applied if f.get("status") == "Fixed"]),
        "total_fixes_applied": len([f for f in fixes_applied if f.get("status") == "Fixed"]),
        "iterations_used": state.get("current_iteration", 1),
        "max_iterations": state.get("max_iterations", 5),
        "score": score_breakdown,
        "score_breakdown": score_breakdown,
        "push_success": push_success,
        "pr_created": pr_number,
        "pull_request_number": pr_number,
        "pr_url": pr_url,
        "ci_cd_timeline": history,
        "fixes": fixes_applied,
        "diagnostic_summary": diagnostic_summary,
    }

    artifacts_dir = state.get("artifacts_dir")
    if artifacts_dir:
        results_file = Path(artifacts_dir) / "results.json"
    elif state.get("run_id"):
        runs_dir = Path(os.environ.get("RIFT_RUNS_DIR", "/tmp/rift/runs"))
        results_file = runs_dir / str(state["run_id"]) / "artifacts" / "results.json"
    else:
        results_file = ROOT_DIR / "results.json"

    try:
        results_file.parent.mkdir(parents=True, exist_ok=True)
        with open(results_file, "w", encoding="utf-8") as f:
            json.dump(results_payload, f, indent=2)
        logger.info(f"Generated results.json at {results_file}")
    except Exception as e:
        logger.error(f"Failed to write results.json: {e}")

    return {
        "ci_cd_passed": ci_cd_passed,
        "push_success": push_success,
        "total_time_seconds": round(total_time, 2),
        "score": score_breakdown,
        "pr_number": pr_number,
        "pr_url": pr_url,
        "results_json_path": str(results_file),
        "final_results": results_payload,
    }
