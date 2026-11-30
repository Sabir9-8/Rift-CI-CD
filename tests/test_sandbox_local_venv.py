import json
import os
import sys
import time
from pathlib import Path

from rift.agents import test_runner
from rift.sandbox import (
    DockerSandboxDriver,
    LocalVenvSandboxDriver,
    SandboxResult,
    build_scrubbed_env,
    get_sandbox_driver,
)


def test_build_scrubbed_env_strips_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_token_value")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-openai-value")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSySecretGeminiKey1234567890")
    monkeypatch.setenv("RIFT_API_KEY", "rift-admin-secret")
    monkeypatch.setenv("REDIS_URL", "redis://:password@host:6379")

    venv_dir = tmp_path / "venv"
    home_dir = tmp_path / "home"
    tmp_dir = tmp_path / "tmp"

    env = build_scrubbed_env(
        venv_path=venv_dir,
        home_dir=home_dir,
        tmp_dir=tmp_dir,
        extra_env={
            "MY_SAFE_FLAG": "1",
            "CUSTOM_TOKEN": "should-be-blocked",
            "PRIVATE_API_KEY": "should-be-blocked",
        },
    )

    assert "GITHUB_TOKEN" not in env
    assert "OPENAI_API_KEY" not in env
    assert "GEMINI_API_KEY" not in env
    assert "RIFT_API_KEY" not in env
    assert "REDIS_URL" not in env
    assert "CUSTOM_TOKEN" not in env
    assert "PRIVATE_API_KEY" not in env
    assert env["MY_SAFE_FLAG"] == "1"
    assert env["HOME"] == str(home_dir)
    assert env["TMPDIR"] == str(tmp_dir)
    assert env["VIRTUAL_ENV"] == str(venv_dir)


def test_local_venv_driver_isolates_venv_and_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_leak_guard")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test_leak_guard")
    monkeypatch.setenv("RIFT_API_KEY", "rift-test-leak-guard")

    workspace = tmp_path / "repo"
    workspace.mkdir()
    sandbox_dir = tmp_path / "sandbox"

    driver = get_sandbox_driver("local_venv")
    assert isinstance(driver, LocalVenvSandboxDriver)

    setup_res = driver.setup_environment(workspace, sandbox_dir, install_deps=False)
    assert setup_res.returncode == 0
    assert (sandbox_dir / "venv").exists()

    probe_code = (
        "import json, os, sys; "
        "print(json.dumps({"
        "'prefix': os.path.realpath(sys.prefix), "
        "'home': os.environ.get('HOME'), "
        "'has_gh': 'GITHUB_TOKEN' in os.environ, "
        "'has_oai': 'OPENAI_API_KEY' in os.environ, "
        "'has_rift': 'RIFT_API_KEY' in os.environ"
        "}))"
    )
    res = driver.run_command(["python3", "-c", probe_code], workspace, sandbox_dir, timeout=30)
    assert res.returncode == 0, res.stderr

    data = json.loads(res.stdout.strip())
    assert data["prefix"] == str((sandbox_dir / "venv").resolve())
    assert data["home"] == str(sandbox_dir / "home")
    assert data["has_gh"] is False
    assert data["has_oai"] is False
    assert data["has_rift"] is False

    driver.cleanup(sandbox_dir)
    assert not sandbox_dir.exists()


def test_local_venv_driver_kills_process_group_on_timeout(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    sandbox_dir = tmp_path / "sandbox"

    driver = LocalVenvSandboxDriver()
    setup_res = driver.setup_environment(workspace, sandbox_dir, install_deps=False)
    assert setup_res.returncode == 0

    pid_file = tmp_path / "child.pid"
    script = (
        "import subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
        "time.sleep(30)"
    )

    t0 = time.monotonic()
    res = driver.run_command(["python3", "-c", script], workspace, sandbox_dir, timeout=1)
    elapsed = time.monotonic() - t0

    assert res.timed_out is True
    assert res.returncode == -1
    assert elapsed < 5.0

    if pid_file.exists():
        child_pid = int(pid_file.read_text().strip())
        time.sleep(0.1)
        alive = True
        try:
            os.kill(child_pid, 0)
        except OSError:
            alive = False
        assert alive is False

    driver.cleanup(sandbox_dir)


def test_docker_sandbox_driver_uses_network_none_and_drops_caps(monkeypatch, tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    sandbox_dir = tmp_path / "sandbox"
    captured = {}

    monkeypatch.setattr("shutil.which", lambda name: "/usr/local/bin/docker" if name == "docker" else None)

    def fake_run(cmd, cwd, env, timeout, driver_name, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = env
        return SandboxResult(returncode=0, stdout="ok", stderr="", driver=driver_name)

    monkeypatch.setattr("rift.sandbox._run_isolated_subprocess", fake_run)

    driver = get_sandbox_driver("docker")
    assert isinstance(driver, DockerSandboxDriver)
    res = driver.run_command(["pytest", "-q"], workspace, sandbox_dir, timeout=45)

    assert res.returncode == 0
    cmd = captured["cmd"]
    assert "--network=none" in cmd
    assert "--read-only" in cmd
    assert "--cap-drop=ALL" in cmd
    assert "--security-opt=no-new-privileges" in cmd
    assert "--user=10001:10001" in cmd
    assert "GITHUB_TOKEN" not in captured["env"]


def test_test_runner_agent_executes_without_secret_leak(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_runner_secret_should_not_leak")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyRunnerSecretKey123456789012")

    repo_dir = tmp_path / "sample_repo"
    repo_dir.mkdir()
    test_file = repo_dir / "test_env_guard.py"
    test_file.write_text(
        "import os\n"
        "def test_no_host_secrets():\n"
        "    assert 'GITHUB_TOKEN' not in os.environ\n"
        "    assert 'GEMINI_API_KEY' not in os.environ\n",
        encoding="utf-8",
    )

    sandbox_dir = tmp_path / "sandbox_out"
    state = {
        "run_id": "test-run-1",
        "clone_path": str(repo_dir),
        "sandbox_dir": str(sandbox_dir),
        "sandbox_driver": "local_venv",
        "test_files": ["test_env_guard.py"],
        "source_files": [],
        "current_iteration": 0,
        "max_iterations": 5,
        "iteration_history": [],
        "skip_dep_install": True,
    }

    result = test_runner.test_runner_agent(state)
    assert result["ci_cd_passed"] is True
    assert result["current_iteration"] == 1
    assert result["iteration_history"][0]["status"] == "passed"
