import json
import subprocess
import time
from pathlib import Path

from rift.agents.publisher import git_publish_agent


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    (repo_dir / "main.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def test_publisher_computes_real_monotonic_time_and_writes_per_run_results(monkeypatch, tmp_path):
    repo_dir = tmp_path / "run_repo"
    artifacts_dir = tmp_path / "run_artifacts"
    _init_git_repo(repo_dir)

    monkeypatch.setattr("rift.agents.publisher.check_gh_available", lambda: False)
    monkeypatch.setattr("rift.agents.publisher.check_gh_authenticated", lambda: False)

    # Simulate a run that took 45 seconds (< 300s -> speed bonus 10)
    fast_state = {
        "run_id": "run-fast-1",
        "clone_path": str(repo_dir),
        "artifacts_dir": str(artifacts_dir),
        "branch_name": "rift/fix-run-fast",
        "repo_url": "https://github.com/owner/repo",
        "team_name": "TEAM",
        "leader_name": "LEADER",
        "token": "",
        "ci_cd_passed": True,
        "initial_errors_count": 3,
        "detected_errors": [{"file": "main.py", "line": 1}],
        "fixes_applied": [{"status": "Fixed", "bug_type": "LINTING", "fix": "x", "line_number": 1}],
        "iteration_history": [{"iteration": 1, "status": "passed"}],
        "start_monotonic": time.monotonic() - 45.0,
    }

    res_fast = git_publish_agent(fast_state)
    assert res_fast["total_time_seconds"] >= 44.0
    assert res_fast["score"]["speed_bonus"] == 10
    assert res_fast["score"]["final_score"] == 110

    expected_file = artifacts_dir / "results.json"
    assert Path(res_fast["results_json_path"]) == expected_file
    assert expected_file.exists()
    written = json.loads(expected_file.read_text(encoding="utf-8"))
    assert written["total_time_seconds"] >= 44.0
    assert written["errors_detected"] == 3
    assert written["run_id"] == "run-fast-1"

    # Simulate a slow run (>= 300s -> no speed bonus)
    slow_artifacts = tmp_path / "run_artifacts_slow"
    slow_state = {
        **fast_state,
        "run_id": "run-slow-2",
        "artifacts_dir": str(slow_artifacts),
        "start_monotonic": time.monotonic() - 350.0,
    }
    res_slow = git_publish_agent(slow_state)
    assert res_slow["total_time_seconds"] >= 349.0
    assert res_slow["score"]["speed_bonus"] == 0
    assert res_slow["score"]["final_score"] == 100
