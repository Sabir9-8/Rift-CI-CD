import subprocess
from pathlib import Path

from rift.agents.analyzer import repo_analyzer_agent
from rift.utils import build_github_auth_git_args


def _create_bare_origin_with_commit(base_dir: Path, default_branch: str = "main") -> Path:
    bare_dir = base_dir / "origin.git"
    seed_dir = base_dir / "seed"
    subprocess.run(["git", "init", "--bare", f"--initial-branch={default_branch}", str(bare_dir)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare_dir), str(seed_dir)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Seed"], cwd=seed_dir, check=True)
    subprocess.run(["git", "config", "user.email", "seed@example.com"], cwd=seed_dir, check=True)

    (seed_dir / "src" / "environment").mkdir(parents=True)
    (seed_dir / "src" / "environment" / "config.py").write_text("ENV = 'prod'\n", encoding="utf-8")
    (seed_dir / "tests").mkdir(parents=True)
    (seed_dir / "tests" / "test_config.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=seed_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=seed_dir, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", default_branch], cwd=seed_dir, check=True, capture_output=True)
    return bare_dir


def test_build_github_auth_git_args_uses_extraheader():
    args = build_github_auth_git_args("ghp_sampleToken123")
    assert len(args) == 2
    assert args[0] == "-c"
    assert args[1].startswith("http.https://github.com/.extraheader=AUTHORIZATION: basic ")


def test_analyzer_per_run_branch_skips_fork_when_push_allowed_and_keeps_config_clean(monkeypatch, tmp_path):
    bare_origin = _create_bare_origin_with_commit(tmp_path, default_branch="develop")
    workspace_dir = tmp_path / "run_ws" / "repo"

    fork_called = {"count": 0}
    monkeypatch.setattr("rift.agents.analyzer.check_push_permission", lambda url, tok: (True, "develop"))
    monkeypatch.setattr(
        "rift.agents.analyzer.fork_repo",
        lambda url, tok: fork_called.__setitem__("count", fork_called["count"] + 1) or None,
    )

    state = {
        "run_id": "abcdef12-3456-7890-abcd-ef1234567890",
        "repo_url": str(bare_origin),
        "team_name": "TEAM ALPHA",
        "leader_name": "SABIR",
        "branch_mode": "per_run",
        "workspace_dir": str(workspace_dir),
        "token": "",
    }

    res = repo_analyzer_agent(state)
    assert fork_called["count"] == 0
    assert res["branch_name"] == "rift/fix-abcdef12"
    assert res["default_branch"] == "develop"
    assert "src/environment/config.py" in res["source_files"]
    assert "tests/test_config.py" in res["test_files"]

    git_cfg = (workspace_dir / ".git" / "config").read_text(encoding="utf-8")
    assert "ghp_" not in git_cfg
    assert "x-access-token" not in git_cfg


def test_analyzer_hackathon_branch_mode_and_fork_when_read_only(monkeypatch, tmp_path):
    bare_upstream = _create_bare_origin_with_commit(tmp_path, default_branch="main")
    workspace_dir = tmp_path / "hack_ws" / "repo"

    fork_calls = []
    monkeypatch.setattr("rift.agents.analyzer.check_push_permission", lambda url, tok: (False, "main"))

    def fake_fork(url, tok):
        fork_calls.append(url)
        return str(bare_upstream)

    monkeypatch.setattr("rift.agents.analyzer.fork_repo", fake_fork)

    state = {
        "run_id": "run-9999",
        "repo_url": "https://github.com/upstream/project",
        "team_name": "RIFT TEAM",
        "leader_name": "SABIR",
        "branch_mode": "hackathon",
        "workspace_dir": str(workspace_dir),
        "token": "ghp_dummyTokenValue12345678901234",
    }

    res = repo_analyzer_agent(state)
    assert len(fork_calls) == 1
    assert res["branch_name"] == "RIFT_TEAM_SABIR_AI_Fix"
    assert res["forked_repo_url"] == str(bare_upstream)
    git_cfg = (workspace_dir / ".git" / "config").read_text(encoding="utf-8")
    assert "ghp_dummyTokenValue" not in git_cfg
