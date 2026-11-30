import subprocess
from pathlib import Path

from rift.agents.publisher import git_publish_agent
from rift.utils import create_pr_with_gh


def _setup_clone_with_bare_remote(tmp_path: Path, base_branch: str = "develop"):
    bare = tmp_path / "remote.git"
    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "--bare", f"--initial-branch={base_branch}", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(clone)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Init"], cwd=clone, check=True)
    subprocess.run(["git", "config", "user.email", "init@example.com"], cwd=clone, check=True)
    (clone / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=clone, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=clone, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", base_branch], cwd=clone, check=True, capture_output=True)

    branch_name = "rift/fix-deadbeef"
    subprocess.run(["git", "checkout", "-b", branch_name], cwd=clone, check=True, capture_output=True)
    return bare, clone, branch_name


def _add_fix_commit(clone: Path) -> None:
    (clone / "app.py").write_text("x = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=clone, check=True)
    subprocess.run(["git", "commit", "-m", "[AI-AGENT] Fix app"], cwd=clone, check=True, capture_output=True)


def test_strict_pr_policy_skips_push_and_pr_when_tests_fail(monkeypatch, tmp_path):
    bare, clone, branch = _setup_clone_with_bare_remote(tmp_path, base_branch="main")
    _add_fix_commit(clone)

    monkeypatch.setattr("rift.agents.publisher.check_gh_available", lambda: False)
    state = {
        "run_id": "deadbeef-0001",
        "clone_path": str(clone),
        "artifacts_dir": str(tmp_path / "art"),
        "branch_name": branch,
        "default_branch": "main",
        "branch_mode": "per_run",
        "pr_policy": "strict",
        "repo_url": "https://github.com/owner/repo",
        "team_name": "TEAM",
        "leader_name": "LEADER",
        "token": "",
        "ci_cd_passed": False,
        "fixes_applied": [{"status": "Fixed", "bug_type": "LOGIC", "file": "app.py", "line_number": 1, "fix": "edit"}],
        "iteration_history": [{"iteration": 1, "status": "failed"}],
        "start_monotonic": 1.0,
    }

    res = git_publish_agent(state)
    assert res["push_success"] is False
    assert res["pr_number"] is None
    assert "strict" in res["final_results"]["pr_skipped_reason"]

    # Confirm fix branch was NEVER pushed to bare remote
    refs = subprocess.run(["git", "ls-remote", str(bare), f"refs/heads/{branch}"], capture_output=True, text=True, check=True)
    assert refs.stdout.strip() == ""


def test_strict_pr_policy_skips_when_zero_new_commits(monkeypatch, tmp_path):
    _, clone, branch = _setup_clone_with_bare_remote(tmp_path, base_branch="main")
    monkeypatch.setattr("rift.agents.publisher.check_gh_available", lambda: False)

    state = {
        "run_id": "deadbeef-0002",
        "clone_path": str(clone),
        "artifacts_dir": str(tmp_path / "art2"),
        "branch_name": branch,
        "default_branch": "main",
        "branch_mode": "per_run",
        "pr_policy": "strict",
        "repo_url": "https://github.com/owner/repo",
        "team_name": "TEAM",
        "leader_name": "LEADER",
        "token": "",
        "ci_cd_passed": True,
        "fixes_applied": [],
        "iteration_history": [{"iteration": 1, "status": "passed"}],
    }

    res = git_publish_agent(state)
    assert res["push_success"] is False
    assert res["pr_number"] is None
    assert "no new commits" in res["final_results"]["pr_skipped_reason"]


def test_publisher_pushes_with_ephemeral_auth_and_uses_dynamic_base_and_draft_policy(monkeypatch, tmp_path):
    bare, clone, branch = _setup_clone_with_bare_remote(tmp_path, base_branch="develop")
    _add_fix_commit(clone)

    captured_gh = {}
    monkeypatch.setattr("rift.agents.publisher.check_gh_available", lambda: True)
    monkeypatch.setattr("rift.agents.publisher.check_gh_authenticated", lambda: True)

    def fake_create_pr(repo_url, branch_name, title, body, base_branch="main", head_owner=None, draft=False):
        captured_gh.update({
            "repo_url": repo_url,
            "branch_name": branch_name,
            "title": title,
            "body": body,
            "base_branch": base_branch,
            "head_owner": head_owner,
            "draft": draft,
        })
        return 77

    monkeypatch.setattr("rift.agents.publisher.create_pr_with_gh", fake_create_pr)

    state = {
        "run_id": "deadbeef-0003",
        "clone_path": str(clone),
        "artifacts_dir": str(tmp_path / "art3"),
        "branch_name": branch,
        "default_branch": "develop",
        "fork_owner": "bot-fork",
        "branch_mode": "per_run",
        "pr_policy": "draft_on_fail",
        "repo_url": "https://github.com/owner/repo",
        "team_name": "TEAM",
        "leader_name": "LEADER",
        "token": "",
        "ci_cd_passed": False,
        "fixes_applied": [{"status": "Fixed", "bug_type": "LOGIC", "file": "app.py", "line_number": 1, "fix": "edit"}],
        "iteration_history": [{"iteration": 1, "status": "failed"}],
    }

    res = git_publish_agent(state)
    assert res["push_success"] is True
    assert res["pr_number"] == 77
    assert res["pr_url"] == "https://github.com/owner/repo/pull/77"
    assert captured_gh["base_branch"] == "develop"
    assert captured_gh["head_owner"] == "bot-fork"
    assert captured_gh["draft"] is True
    assert captured_gh["title"].startswith("[DRAFT - Unverified]")

    refs = subprocess.run(["git", "ls-remote", str(bare), f"refs/heads/{branch}"], capture_output=True, text=True, check=True)
    assert f"refs/heads/{branch}" in refs.stdout

    git_cfg = (clone / ".git" / "config").read_text(encoding="utf-8")
    assert "ghp_" not in git_cfg
    assert "AUTHORIZATION" not in git_cfg


def test_create_pr_with_gh_does_not_escape_quotes_and_supports_draft(monkeypatch):
    monkeypatch.setattr("rift.utils.check_gh_available", lambda: True)
    monkeypatch.setattr("rift.utils.check_gh_authenticated", lambda: True)
    recorded = {}

    def fake_run(cmd, capture_output=True, text=True, timeout=30):
        recorded["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "https://github.com/o/r/pull/91\n", "")

    monkeypatch.setattr("rift.utils.subprocess.run", fake_run)

    pr_num = create_pr_with_gh(
        "https://github.com/o/r",
        "rift/fix-1234",
        'Fix "quoted" title',
        'Body with "quotes"',
        base_branch="trunk",
        head_owner="forker",
        draft=True,
    )
    assert pr_num == 91
    cmd = recorded["cmd"]
    assert "--base" in cmd and cmd[cmd.index("--base") + 1] == "trunk"
    assert "--head" in cmd and cmd[cmd.index("--head") + 1] == "forker:rift/fix-1234"
    assert cmd[cmd.index("--title") + 1] == 'Fix "quoted" title'
    assert cmd[cmd.index("--body") + 1] == 'Body with "quotes"'
    assert "--draft" in cmd
