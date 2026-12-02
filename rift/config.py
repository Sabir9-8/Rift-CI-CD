"""
Configuration management for Rift Agent.
"""

import os
from dataclasses import dataclass
from typing import Optional

VALID_SANDBOX_DRIVERS = ("local_venv", "docker")
VALID_PR_POLICIES = ("strict", "draft_on_fail")
VALID_BRANCH_MODES = ("per_run", "hackathon")


@dataclass
class RiftConfig:
    """Configuration class for RiftAgent workflow and sandbox execution."""

    # GitHub Configuration
    github_token: str = ""
    repo_url: str = ""

    # Team Configuration
    team_name: str = ""
    leader_name: str = ""

    # AI Provider Configuration
    openai_api_key: Optional[str] = None
    gemini_api_key: Optional[str] = None
    groq_api_key: Optional[str] = None
    openai_model: str = "gpt-4o-mini"
    groq_model: str = "llama-3.3-70b-versatile"
    openai_temperature: float = 0.1
    openai_max_tokens: int = 1024

    # Repository & Workspace Configuration
    runs_dir: str = "/tmp/rift/runs"
    clone_dir: str = "/tmp/repo_clone"
    default_branch: str = "main"

    # Sandbox & Policy Configuration (Render defaults)
    sandbox_driver: str = "local_venv"
    sandbox_image: str = "riftagent-sandbox:latest"
    pr_policy: str = "strict"
    branch_mode: str = "per_run"
    install_timeout: int = 180
    test_timeout: int = 120
    sandbox_memory_mb: int = 2048
    sandbox_cpu_seconds: int = 120

    # Fix Configuration
    max_fixes: int = 5

    # Logging
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "RiftConfig":
        """Create configuration from safe environment defaults (secrets stay optional)."""
        sandbox_driver = os.environ.get("SANDBOX_DRIVER", "local_venv").strip() or "local_venv"
        pr_policy = os.environ.get("PR_POLICY", "strict").strip() or "strict"
        branch_mode = os.environ.get("BRANCH_MODE", "per_run").strip() or "per_run"

        return cls(
            github_token=os.environ.get("GITHUB_TOKEN", ""),
            repo_url=os.environ.get("REPO_URL", ""),
            team_name=os.environ.get("TEAM_NAME", ""),
            leader_name=os.environ.get("LEADER_NAME", ""),
            openai_api_key=os.environ.get("OPENAI_API_KEY"),
            gemini_api_key=os.environ.get("GEMINI_API_KEY"),
            groq_api_key=os.environ.get("GROQ_API_KEY"),
            openai_model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
            groq_model=os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile"),
            runs_dir=os.environ.get("RIFT_RUNS_DIR", "/tmp/rift/runs"),
            clone_dir=os.environ.get("CLONE_DIR", "/tmp/repo_clone"),
            default_branch=os.environ.get("DEFAULT_BRANCH", "main"),
            sandbox_driver=sandbox_driver,
            sandbox_image=os.environ.get("RIFT_SANDBOX_IMAGE", "riftagent-sandbox:latest"),
            pr_policy=pr_policy,
            branch_mode=branch_mode,
            install_timeout=int(os.environ.get("RIFT_INSTALL_TIMEOUT", "180")),
            test_timeout=int(os.environ.get("RIFT_TEST_TIMEOUT", "120")),
            sandbox_memory_mb=int(os.environ.get("RIFT_SANDBOX_MEMORY_MB", "2048")),
            sandbox_cpu_seconds=int(os.environ.get("RIFT_SANDBOX_CPU_SECONDS", "120")),
            max_fixes=int(os.environ.get("MAX_FIXES", "5")),
            log_level=os.environ.get("LOG_LEVEL", "INFO"),
        )

    def validate(self) -> tuple[bool, str]:
        """Validate the configuration."""
        if not self.repo_url:
            return False, "Repository URL is required"
        if not self.team_name:
            return False, "Team name is required"
        if not self.leader_name:
            return False, "Leader name is required"
        if self.sandbox_driver not in VALID_SANDBOX_DRIVERS:
            return False, f"Invalid sandbox_driver: {self.sandbox_driver}"
        if self.pr_policy not in VALID_PR_POLICIES:
            return False, f"Invalid pr_policy: {self.pr_policy}"
        if self.branch_mode not in VALID_BRANCH_MODES:
            return False, f"Invalid branch_mode: {self.branch_mode}"
        return True, ""


default_config = RiftConfig()
