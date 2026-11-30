import io
import json
import os
import sys
from pathlib import Path

from rift import cli
from rift.config import RiftConfig


def test_config_defaults_and_validation():
    cfg = RiftConfig(
        repo_url="https://github.com/owner/repo",
        team_name="TEAM_A",
        leader_name="LEADER",
    )
    ok, msg = cfg.validate()
    assert ok is True
    assert msg == ""
    assert cfg.sandbox_driver == "local_venv"
    assert cfg.pr_policy == "strict"
    assert cfg.branch_mode == "per_run"

    bad_driver = RiftConfig(
        repo_url="https://github.com/owner/repo",
        team_name="TEAM_A",
        leader_name="LEADER",
        sandbox_driver="invalid",
    )
    ok, _ = bad_driver.validate()
    assert ok is False


def test_sanitize_sensitive_data_scrubs_all_secret_patterns():
    raw = (
        "clone https://ghp_1234567890abcdef1234567890abcdef1234@github.com/a/b "
        "pat=github_pat_11ABCDEFGH0123456789_xyz "
        "oai=sk-proj-abc1234567890defgh "
        "gem=AIzaSyDummySecretValue1234567890 "
        "custom=super_secret_token_99"
    )
    scrubbed = cli.sanitize_sensitive_data(
        raw,
        token="super_secret_token_99",
        extra_secrets=["extra_api_secret"],
    )
    assert "ghp_1234" not in scrubbed
    assert "github_pat_11ABCDEFGH" not in scrubbed
    assert "sk-proj-abc1234567890defgh" not in scrubbed
    assert "AIzaSyDummySecretValue" not in scrubbed
    assert "super_secret_token_99" not in scrubbed
    assert "https://***@github.com/a/b" in scrubbed


def test_cli_main_does_not_mutate_os_environ_and_cleans_sandbox(monkeypatch, tmp_path, capsys):
    for key in ("GITHUB_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RIFT_RUNS_DIR", str(tmp_path / "runs"))

    payload = {
        "runId": "run-sec-001",
        "repoUrl": "https://github.com/owner/repo",
        "teamName": "RIFT",
        "leaderName": "SABIR",
        "token": "ghp_should_stay_out_of_os_environ_123456",
        "openaiKey": "sk-should_stay_out_of_os_environ_123456",
        "geminiKey": "AIzaShouldStayOutOfOsEnviron1234567890",
        "retryLimit": 2,
    }

    observed_state = {}

    class DummyWorkflow:
        def invoke(self, initial_state):
            observed_state.update(initial_state)
            # Simulate sandbox dir and cloned workspace created during run
            sandbox_path = Path(initial_state["sandbox_dir"])
            (sandbox_path / "venv").mkdir(parents=True, exist_ok=True)
            workspace_path = Path(initial_state["workspace_dir"])
            workspace_path.mkdir(parents=True, exist_ok=True)
            (workspace_path / "dummy.py").write_text("x = 1\n", encoding="utf-8")
            # Crucial invariant: os.environ must NOT have credentials injected
            assert "GITHUB_TOKEN" not in os.environ
            assert "OPENAI_API_KEY" not in os.environ
            assert "GEMINI_API_KEY" not in os.environ
            return {
                **initial_state,
                "ci_cd_passed": True,
                "branch_name": "rift/fix-run-sec",
                "score": {"base_score": 100, "speed_bonus": 10, "efficiency_penalty": 0, "final_score": 110},
                "final_results": {
                    "success": True,
                    "repository_url": initial_state["repo_url"],
                    "branch_name": "rift/fix-run-sec",
                    "final_status": "PASSED",
                    "token_echo": initial_state["token"],
                },
            }

    monkeypatch.setattr(sys, "argv", ["rift.cli"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(cli, "create_healing_graph", lambda: DummyWorkflow())
    monkeypatch.setattr(cli, "save_results_json", lambda data, output_path=None: tmp_path / "results.json")

    cli.main()

    assert "GITHUB_TOKEN" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ
    assert "GEMINI_API_KEY" not in os.environ
    assert not Path(observed_state["sandbox_dir"]).exists()
    assert not Path(observed_state["workspace_dir"]).exists()

    out = capsys.readouterr().out
    assert "RESULT:" in out
    assert "ghp_should_stay_out_of_os_environ_123456" not in out
