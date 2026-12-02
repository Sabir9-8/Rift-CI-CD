"""
Rift CLI - Secure execution entrypoint for RiftAgent.
Accepts JSON configuration payload via STDIN or file argument.
"""

import sys
import os
import json
import uuid
import time
import shutil
import logging
import traceback
import argparse
from pathlib import Path
from typing import Dict, Any, Optional

# Ensure rift package is on sys.path
SCRIPT_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPT_DIR.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from rift.config import RiftConfig
from rift.events import sanitize_sensitive_data
from rift.graph import create_healing_graph
from rift.sandbox import get_sandbox_driver

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("rift.cli")


def save_results_json(data: Dict[str, Any], output_path: Optional[Path] = None) -> Path:
    """Save results.json to the target output path."""
    if output_path is None:
        output_path = ROOT_DIR / "results.json"

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        logger.info(f"Generated results.json at {output_path}")
    except Exception as e:
        logger.error(f"Failed to write results.json: {e}")
    return output_path


def parse_payload() -> Dict[str, Any]:
    """Parse JSON payload from command line arguments or stdin."""
    parser = argparse.ArgumentParser(description="Run Rift CI/CD Agent securely")
    parser.add_argument("--config", "-c", type=str, help="Path to input JSON config file")
    args = parser.parse_args()

    if args.config:
        with open(args.config, "r", encoding="utf-8") as f:
            return json.load(f)

    stdin_content = sys.stdin.read().strip()
    if not stdin_content:
        raise ValueError("No input JSON configuration received via STDIN or --config")

    return json.loads(stdin_content)


def build_initial_state(payload: Dict[str, Any], cfg: RiftConfig) -> Dict[str, Any]:
    """Build initial AgentState from payload without mutating process-wide os.environ."""
    run_id = str(payload.get("runId") or payload.get("run_id") or uuid.uuid4())
    repo_url = payload.get("repoUrl") or payload.get("repo_url") or ""
    team_name = payload.get("teamName") or payload.get("team_name") or ""
    leader_name = payload.get("leaderName") or payload.get("leader_name") or ""
    token = payload.get("token") or cfg.github_token or ""
    openai_key = payload.get("openaiKey") or payload.get("openai_api_key") or cfg.openai_api_key or ""
    gemini_key = payload.get("geminiKey") or payload.get("gemini_api_key") or cfg.gemini_api_key or ""
    groq_key = payload.get("groqKey") or payload.get("groq_api_key") or cfg.groq_api_key or ""
    retry_limit = int(payload.get("retryLimit") or payload.get("retry_limit") or cfg.max_fixes or 5)

    sandbox_driver = payload.get("sandboxDriver") or payload.get("sandbox_driver") or cfg.sandbox_driver
    pr_policy = payload.get("prPolicy") or payload.get("pr_policy") or cfg.pr_policy
    branch_mode = payload.get("branchMode") or payload.get("branch_mode") or cfg.branch_mode

    run_root = Path(cfg.runs_dir) / run_id
    sandbox_dir = run_root / "sandbox"

    head_sha = payload.get("headSha") or payload.get("head_sha")

    return {
        "run_id": run_id,
        "workspace_dir": str(run_root / "repo"),
        "artifacts_dir": str(run_root / "artifacts"),
        "sandbox_dir": str(sandbox_dir),
        "sandbox_driver": sandbox_driver,
        "pr_policy": pr_policy,
        "branch_mode": branch_mode,
        "start_monotonic": time.monotonic(),
        "repo_url": repo_url,
        "default_branch": "main",
        "fork_owner": None,
        "head_sha": head_sha,
        "team_name": team_name,
        "leader_name": leader_name,
        "token": token,
        "openai_key": openai_key,
        "gemini_key": gemini_key,
        "groq_key": groq_key,
        "clone_path": "",
        "max_iterations": retry_limit,
        "current_iteration": 0,
        "source_files": [],
        "test_files": [],
        "iteration_history": [],
        "detected_errors": [],
        "initial_errors_count": None,
        "fixes_applied": [],
        "ci_cd_passed": False,
        "total_time_seconds": 0.0,
        "score": {},
        "pr_number": None,
        "pr_url": None,
        "push_success": False,
        "forked_repo_url": None,
        "error_message": None,
        "results_json_path": None,
    }


def main():
    try:
        payload = parse_payload()
    except Exception as e:
        error_msg = f"Failed to parse input configuration: {e}"
        logger.error(error_msg)
        print(f"ERROR:{error_msg}", flush=True)
        sys.exit(1)

    cfg = RiftConfig.from_env()
    initial_state = build_initial_state(payload, cfg)

    repo_url = initial_state["repo_url"]
    team_name = initial_state["team_name"]
    leader_name = initial_state["leader_name"]
    token = initial_state["token"]
    openai_key = initial_state["openai_key"]
    gemini_key = initial_state["gemini_key"]
    groq_key = initial_state["groq_key"]
    retry_limit = initial_state["max_iterations"]
    sandbox_dir = Path(initial_state["sandbox_dir"])

    if not repo_url or not team_name or not leader_name:
        error_msg = "Missing required fields: repo_url, team_name, leader_name"
        logger.error(error_msg)
        print(f"ERROR:{error_msg}", flush=True)
        sys.exit(1)

    logger.info(
        f"Starting Multi-Agent Healing Graph (run_id={initial_state['run_id']}, "
        f"sandbox={initial_state['sandbox_driver']}) for repository: {repo_url}"
    )
    logger.info(f"Team: {team_name}, Leader: {leader_name}, Retry Limit: {retry_limit}")

    start_time = time.monotonic()
    workflow = create_healing_graph()

    artifacts_dir = Path(initial_state["artifacts_dir"])
    results_path = artifacts_dir / "results.json"

    try:
        final_state = workflow.invoke(initial_state)
        total_elapsed = round(max(0.0, time.monotonic() - start_time), 2)

        if final_state.get("final_results"):
            result = dict(final_state["final_results"])
            if not result.get("total_time_seconds"):
                result["total_time_seconds"] = total_elapsed
        else:
            errors_detected = (
                final_state.get("initial_errors_count")
                if final_state.get("initial_errors_count") is not None
                else len(final_state.get("detected_errors", []))
            )
            result = {
                "run_id": initial_state["run_id"],
                "success": final_state.get("ci_cd_passed", False),
                "repository_url": repo_url,
                "team_name": team_name,
                "leader_name": leader_name,
                "branch_name": final_state.get("branch_name", ""),
                "final_status": "PASSED" if final_state.get("ci_cd_passed") else "FAILED",
                "total_time_seconds": total_elapsed,
                "errors_detected": errors_detected,
                "fixes_applied": len([f for f in final_state.get("fixes_applied", []) if f.get("status") == "Fixed"]),
                "pr_created": final_state.get("pr_number"),
                "pr_url": final_state.get("pr_url"),
                "score": final_state.get("score"),
                "fixes": final_state.get("fixes_applied", []),
                "ci_cd_timeline": final_state.get("iteration_history", []),
            }

        save_results_json(result, output_path=results_path)

        sanitized_json = sanitize_sensitive_data(
            json.dumps(result),
            token=token,
            extra_secrets=[openai_key, gemini_key, groq_key],
        )
        print(f"RESULT:{sanitized_json}", flush=True)

    except Exception as e:
        tb = traceback.format_exc()
        sanitized_error = sanitize_sensitive_data(
            str(e), token=token, extra_secrets=[openai_key, gemini_key, groq_key]
        )
        sanitized_tb = sanitize_sensitive_data(
            tb, token=token, extra_secrets=[openai_key, gemini_key, groq_key]
        )
        logger.error(f"Agent execution failed: {sanitized_error}\n{sanitized_tb}")
        print(f"ERROR:{sanitized_error}", flush=True)
        sys.exit(1)
    finally:
        driver = get_sandbox_driver(initial_state["sandbox_driver"])
        driver.cleanup(sandbox_dir)
        if os.environ.get("RIFT_KEEP_WORKSPACE") != "true":
            workspace_dir = Path(initial_state["workspace_dir"])
            if workspace_dir.exists():
                shutil.rmtree(workspace_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
