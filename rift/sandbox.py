"""
SandboxRunner adapter isolating untrusted target repository execution.

Supports:
  - `local_venv` (default on Render): isolated per-run virtualenv + completely
    scrubbed environment + POSIX rlimits + process-group teardown.
  - `docker`: ephemeral `--network=none` container execution when a Docker
    daemon or socket proxy is available.
"""

from __future__ import annotations

import os
import re
import sys
import time
import shlex
import shutil
import signal
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Protocol

try:
    import resource
except ImportError:  # pragma: no cover - Windows fallback
    resource = None  # type: ignore[assignment]

logger = logging.getLogger("rift.sandbox")

_SECRET_KEY_PATTERN = re.compile(
    r"(TOKEN|KEY|SECRET|PASSWORD|PASS|AUTH|COOKIE|CREDENTIAL|REDIS|DATABASE)",
    re.IGNORECASE,
)

SAFE_SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin"


@dataclass
class SandboxResult:
    """Outcome from running a command inside an execution sandbox."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    driver: str = "local_venv"
    duration_seconds: float = 0.0
    venv_path: Optional[str] = None


def build_scrubbed_env(
    venv_path: Optional[Path] = None,
    home_dir: Optional[Path] = None,
    tmp_dir: Optional[Path] = None,
    extra_env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Construct a minimal env dict with zero host/orchestrator credentials."""
    path_parts: List[str] = []
    if venv_path is not None:
        bin_dir = venv_path / ("Scripts" if os.name == "nt" else "bin")
        path_parts.append(str(bin_dir))
    base_path = os.environ.get("PATH") or SAFE_SYSTEM_PATH
    path_parts.append(base_path)

    env: Dict[str, str] = {
        "PATH": os.pathsep.join(path_parts),
        "HOME": str(home_dir) if home_dir else "/tmp",
        "TMPDIR": str(tmp_dir) if tmp_dir else "/tmp",
        "TEMP": str(tmp_dir) if tmp_dir else "/tmp",
        "TMP": str(tmp_dir) if tmp_dir else "/tmp",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "NO_COLOR": "1",
    }
    if venv_path is not None:
        env["VIRTUAL_ENV"] = str(venv_path)

    if extra_env:
        for key, value in extra_env.items():
            if _SECRET_KEY_PATTERN.search(key):
                logger.debug(f"Blocked potentially sensitive env key from sandbox: {key}")
                continue
            env[key] = str(value)

    return env


def _make_preexec_limiter(cpu_seconds: int, memory_mb: int, file_size_mb: int = 512):
    """Create a POSIX preexec_fn setting process-group isolation and rlimits."""
    if resource is None:
        return None

    def _apply_limits() -> None:
        try:
            os.setsid()
        except OSError:
            pass

        def _cap(limit_name: int, target_val: int) -> None:
            try:
                soft, hard = resource.getrlimit(limit_name)
                if hard != resource.RLIM_INFINITY and target_val > hard:
                    target_val = hard
                capped_soft = target_val if soft == resource.RLIM_INFINITY else min(soft, target_val)
                resource.setrlimit(limit_name, (capped_soft, hard if hard != resource.RLIM_INFINITY else target_val))
            except (ValueError, OSError):
                pass

        if cpu_seconds > 0:
            _cap(resource.RLIMIT_CPU, cpu_seconds)
        if file_size_mb > 0:
            _cap(resource.RLIMIT_FSIZE, file_size_mb * 1024 * 1024)
        # Apply virtual address space cap strictly on Linux (macOS Mach VM reserves large virtual arenas)
        if sys.platform.startswith("linux") and memory_mb > 0 and hasattr(resource, "RLIMIT_AS"):
            _cap(resource.RLIMIT_AS, memory_mb * 1024 * 1024)

    return _apply_limits


def _kill_process_group(proc: subprocess.Popen) -> None:
    """Terminate an entire process group cleanly."""
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_isolated_subprocess(
    cmd: List[str],
    cwd: Path,
    env: Dict[str, str],
    timeout: int,
    driver_name: str,
    memory_mb: int = 2048,
    cpu_seconds: int = 120,
    venv_path: Optional[Path] = None,
) -> SandboxResult:
    """Execute command inside a dedicated process group with rlimits and timeout teardown."""
    start = time.monotonic()
    preexec_fn = _make_preexec_limiter(cpu_seconds=cpu_seconds, memory_mb=memory_mb)

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=preexec_fn,
        )
    except FileNotFoundError as exc:
        return SandboxResult(
            returncode=127,
            stdout="",
            stderr=str(exc),
            timed_out=False,
            driver=driver_name,
            duration_seconds=round(time.monotonic() - start, 3),
            venv_path=str(venv_path) if venv_path else None,
        )
    except Exception as exc:
        return SandboxResult(
            returncode=-1,
            stdout="",
            stderr=str(exc),
            timed_out=False,
            driver=driver_name,
            duration_seconds=round(time.monotonic() - start, 3),
            venv_path=str(venv_path) if venv_path else None,
        )

    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return SandboxResult(
            returncode=proc.returncode,
            stdout=stdout or "",
            stderr=stderr or "",
            timed_out=False,
            driver=driver_name,
            duration_seconds=round(time.monotonic() - start, 3),
            venv_path=str(venv_path) if venv_path else None,
        )
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except Exception:
            stdout, stderr = "", ""
        timeout_msg = f"Command timed out after {timeout}s and process group was terminated."
        combined_err = f"{stderr}\n{timeout_msg}".strip() if stderr else timeout_msg
        return SandboxResult(
            returncode=-1,
            stdout=stdout or "",
            stderr=combined_err,
            timed_out=True,
            driver=driver_name,
            duration_seconds=round(time.monotonic() - start, 3),
            venv_path=str(venv_path) if venv_path else None,
        )


class SandboxDriver(Protocol):
    """Protocol implemented by all execution sandbox backends."""

    driver_name: str

    def setup_environment(
        self, workspace: Path, sandbox_dir: Path, install_deps: bool = True
    ) -> SandboxResult: ...

    def run_command(
        self,
        cmd: List[str],
        workspace: Path,
        sandbox_dir: Path,
        timeout: int = 120,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> SandboxResult: ...

    def cleanup(self, sandbox_dir: Path) -> None: ...


class LocalVenvSandboxDriver:
    """
    Render-compatible sandbox driver executing commands inside a per-run
    isolated Python virtualenv with scrubbed environment variables and rlimits.
    """

    driver_name = "local_venv"

    def __init__(
        self,
        install_timeout: int = 180,
        memory_mb: int = 2048,
        cpu_seconds: int = 120,
    ) -> None:
        self.install_timeout = install_timeout
        self.memory_mb = memory_mb
        self.cpu_seconds = cpu_seconds

    @staticmethod
    def _paths(sandbox_dir: Path) -> tuple[Path, Path, Path]:
        venv_dir = sandbox_dir / "venv"
        home_dir = sandbox_dir / "home"
        tmp_dir = sandbox_dir / "tmp"
        return venv_dir, home_dir, tmp_dir

    @staticmethod
    def _venv_bin(venv_dir: Path, executable: str) -> Path:
        folder = "Scripts" if os.name == "nt" else "bin"
        suffix = ".exe" if os.name == "nt" and not executable.endswith(".exe") else ""
        return venv_dir / folder / f"{executable}{suffix}"

    def setup_environment(
        self, workspace: Path, sandbox_dir: Path, install_deps: bool = True
    ) -> SandboxResult:
        """Create per-run venv and install target project dependencies if manifests exist."""
        venv_dir, home_dir, tmp_dir = self._paths(sandbox_dir)
        home_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)

        venv_python = self._venv_bin(venv_dir, "python")
        if not venv_python.exists():
            uv_bin = shutil.which("uv")
            create_cmd = (
                [uv_bin, "venv", "--clear", str(venv_dir)]
                if uv_bin
                else [sys.executable, "-m", "venv", "--clear", str(venv_dir)]
            )
            env = build_scrubbed_env(home_dir=home_dir, tmp_dir=tmp_dir)
            res = _run_isolated_subprocess(
                create_cmd,
                cwd=workspace,
                env=env,
                timeout=60,
                driver_name=self.driver_name,
                memory_mb=self.memory_mb,
                cpu_seconds=60,
                venv_path=venv_dir,
            )
            if res.returncode != 0:
                return res

        if not install_deps:
            return SandboxResult(
                returncode=0,
                stdout="Sandbox venv ready (dependency installation skipped).",
                stderr="",
                driver=self.driver_name,
                venv_path=str(venv_dir),
            )

        install_cmds = self._detect_install_commands(workspace, venv_dir)
        if not install_cmds:
            return SandboxResult(
                returncode=0,
                stdout="Sandbox venv ready (no dependency manifest detected).",
                stderr="",
                driver=self.driver_name,
                venv_path=str(venv_dir),
            )

        env = build_scrubbed_env(venv_path=venv_dir, home_dir=home_dir, tmp_dir=tmp_dir)
        logs: List[str] = []
        for cmd in install_cmds:
            res = _run_isolated_subprocess(
                cmd,
                cwd=workspace,
                env=env,
                timeout=self.install_timeout,
                driver_name=self.driver_name,
                memory_mb=self.memory_mb,
                cpu_seconds=self.install_timeout,
                venv_path=venv_dir,
            )
            logs.append(res.stdout)
            if res.returncode != 0:
                return SandboxResult(
                    returncode=res.returncode,
                    stdout="\n".join(logs),
                    stderr=res.stderr,
                    timed_out=res.timed_out,
                    driver=self.driver_name,
                    duration_seconds=res.duration_seconds,
                    venv_path=str(venv_dir),
                )

        return SandboxResult(
            returncode=0,
            stdout="\n".join(logs),
            stderr="",
            driver=self.driver_name,
            venv_path=str(venv_dir),
        )

    def _detect_install_commands(self, workspace: Path, venv_dir: Path) -> List[List[str]]:
        """Build dependency install commands using uv if available, otherwise venv pip."""
        uv_bin = shutil.which("uv")
        venv_python = str(self._venv_bin(venv_dir, "python"))
        cmds: List[List[str]] = []

        def _pip_install(*args: str) -> List[str]:
            if uv_bin:
                return [uv_bin, "pip", "install", "--python", venv_python, *args]
            return [venv_python, "-m", "pip", "install", "--no-input", *args]

        req_files = [
            name
            for name in ("requirements.txt", "requirements-dev.txt", "requirements-test.txt")
            if (workspace / name).exists()
        ]
        for req in req_files:
            cmds.append(_pip_install("-r", req))

        if (workspace / "pyproject.toml").exists() or (workspace / "setup.py").exists():
            cmds.append(_pip_install("-e", "."))

        if cmds and not self._venv_bin(venv_dir, "pytest").exists():
            cmds.append(_pip_install("pytest"))

        return cmds

    def _resolve_command(self, cmd: List[str], venv_dir: Path) -> List[str]:
        """Bind python/pytest commands strictly to the per-run virtualenv when present."""
        if not cmd:
            return cmd
        head = cmd[0]
        if head in ("python", "python3"):
            venv_py = self._venv_bin(venv_dir, "python")
            if venv_py.exists():
                return [str(venv_py), *cmd[1:]]
        elif head == "pytest":
            venv_pytest = self._venv_bin(venv_dir, "pytest")
            if venv_pytest.exists():
                return [str(venv_pytest), *cmd[1:]]
        elif head in ("ruff", "mypy", "flake8"):
            venv_tool = self._venv_bin(venv_dir, head)
            if venv_tool.exists():
                return [str(venv_tool), *cmd[1:]]
        return cmd

    def run_command(
        self,
        cmd: List[str],
        workspace: Path,
        sandbox_dir: Path,
        timeout: int = 120,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> SandboxResult:
        """Execute a command inside the isolated per-run virtualenv with scrubbed env."""
        venv_dir, home_dir, tmp_dir = self._paths(sandbox_dir)
        home_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)

        resolved_cmd = self._resolve_command(cmd, venv_dir)
        use_venv = venv_dir.exists()
        env = build_scrubbed_env(
            venv_path=venv_dir if use_venv else None,
            home_dir=home_dir,
            tmp_dir=tmp_dir,
            extra_env=extra_env,
        )
        return _run_isolated_subprocess(
            resolved_cmd,
            cwd=workspace,
            env=env,
            timeout=timeout,
            driver_name=self.driver_name,
            memory_mb=self.memory_mb,
            cpu_seconds=min(timeout, self.cpu_seconds) if timeout > 0 else self.cpu_seconds,
            venv_path=venv_dir if use_venv else None,
        )

    def cleanup(self, sandbox_dir: Path) -> None:
        """Remove ephemeral venv, home, and tmp directories."""
        shutil.rmtree(sandbox_dir, ignore_errors=True)


class DockerSandboxDriver:
    """
    Containerized sandbox driver executing commands inside ephemeral `--network=none`
    Docker containers with strict capability, filesystem, memory, and PID caps.
    """

    driver_name = "docker"

    def __init__(
        self,
        image: str = "riftagent-sandbox:latest",
        memory: str = "2g",
        cpus: str = "2",
        pids_limit: int = 128,
        install_timeout: int = 180,
    ) -> None:
        self.image = image
        self.memory = memory
        self.cpus = cpus
        self.pids_limit = pids_limit
        self.install_timeout = install_timeout

    def _base_docker_args(
        self, workspace: Path, sandbox_dir: Path, network: str = "none"
    ) -> List[str]:
        venv_dir = sandbox_dir / "venv"
        venv_dir.mkdir(parents=True, exist_ok=True)
        return [
            "docker",
            "run",
            "--rm",
            f"--network={network}",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=256m",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=10001:10001",
            f"--cpus={self.cpus}",
            f"--memory={self.memory}",
            f"--pids-limit={self.pids_limit}",
            "-v",
            f"{workspace.resolve()}:/workspace",
            "-v",
            f"{venv_dir.resolve()}:/rift-venv",
            "-w",
            "/workspace",
            "-e",
            "HOME=/tmp",
            "-e",
            "TMPDIR=/tmp",
            "-e",
            "VIRTUAL_ENV=/rift-venv",
            "-e",
            "PATH=/rift-venv/bin:/usr/local/bin:/usr/bin:/bin",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
        ]

    def setup_environment(
        self, workspace: Path, sandbox_dir: Path, install_deps: bool = True
    ) -> SandboxResult:
        """Create `/rift-venv` and install repo manifests inside an ephemeral container."""
        if not shutil.which("docker"):
            return SandboxResult(
                returncode=127,
                stdout="",
                stderr="docker binary not found; cannot use SANDBOX_DRIVER=docker",
                driver=self.driver_name,
            )

        setup_script = "uv venv /rift-venv || python3 -m venv /rift-venv"
        if install_deps:
            setup_script += (
                " && if [ -f requirements.txt ]; then uv pip install --python /rift-venv/bin/python -r requirements.txt; fi"
                " && if [ -f pyproject.toml ] || [ -f setup.py ]; then uv pip install --python /rift-venv/bin/python -e .; fi"
                " && uv pip install --python /rift-venv/bin/python pytest"
            )

        cmd = [
            *self._base_docker_args(workspace, sandbox_dir, network="bridge" if install_deps else "none"),
            self.image,
            "sh",
            "-lc",
            setup_script,
        ]
        return _run_isolated_subprocess(
            cmd,
            cwd=workspace,
            env=build_scrubbed_env(),
            timeout=self.install_timeout,
            driver_name=self.driver_name,
            venv_path=sandbox_dir / "venv",
        )

    def run_command(
        self,
        cmd: List[str],
        workspace: Path,
        sandbox_dir: Path,
        timeout: int = 120,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> SandboxResult:
        """Run a command inside a `--network=none` ephemeral sandbox container."""
        if not shutil.which("docker"):
            return SandboxResult(
                returncode=127,
                stdout="",
                stderr="docker binary not found; cannot use SANDBOX_DRIVER=docker",
                driver=self.driver_name,
            )

        docker_cmd = self._base_docker_args(workspace, sandbox_dir, network="none")
        if extra_env:
            for k, v in extra_env.items():
                if not _SECRET_KEY_PATTERN.search(k):
                    docker_cmd.extend(["-e", f"{k}={v}"])
        docker_cmd.extend([self.image, "sh", "-lc", " ".join(shlex.quote(c) for c in cmd)])

        return _run_isolated_subprocess(
            docker_cmd,
            cwd=workspace,
            env=build_scrubbed_env(),
            timeout=timeout,
            driver_name=self.driver_name,
            venv_path=sandbox_dir / "venv",
        )

    def cleanup(self, sandbox_dir: Path) -> None:
        shutil.rmtree(sandbox_dir, ignore_errors=True)


def get_sandbox_driver(driver_name: Optional[str] = None) -> SandboxDriver:
    """Return configured sandbox driver (`local_venv` default on Render)."""
    selected = (driver_name or os.environ.get("SANDBOX_DRIVER") or "local_venv").strip().lower()
    if selected == "docker":
        return DockerSandboxDriver(
            image=os.environ.get("RIFT_SANDBOX_IMAGE", "riftagent-sandbox:latest")
        )
    if selected != "local_venv":
        logger.warning(f"Unknown SANDBOX_DRIVER '{selected}', falling back to 'local_venv'")
    return LocalVenvSandboxDriver()
