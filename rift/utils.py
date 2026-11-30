"""
Utility functions for Rift Agent.
"""

import re
import time
import base64
import shutil
import subprocess
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple


def extract_file_from_error(error_line: str) -> Optional[str]:
    """
    Extract file path from an error line.
    
    Args:
        error_line: Line containing error information.
        
    Returns:
        File path if found, None otherwise.
    """
    patterns = [
        r'File\s+"([^"]+)"',
        r'(/[^\s]+\.py)',
        r'([^\s]+\.py)',
    ]
    
    for pattern in patterns:
        match = re.search(pattern, error_line)
        if match:
            return match.group(1)
    
    return None


def extract_line_from_error(error_line: str) -> Optional[int]:
    """
    Extract line number from an error line.
    
    Args:
        error_line: Line containing error information.
        
    Returns:
        Line number if found, None otherwise.
    """
    patterns = [
        r'line\s+(\d+)',
        r':(\d+)\s*:',
    ]
    
    for pattern in patterns:
        match = re.search(pattern, error_line)
        if match:
            return int(match.group(1))
    
    return None


def sanitize_branch_name(name: str) -> str:
    """
    Sanitize a string to be a valid Git branch name.
    
    Args:
        name: Original name.
        
    Returns:
        Sanitized branch name.
    """
    # Replace spaces and special chars with underscores
    sanitized = re.sub(r'[^\w\-.]', '_', name)
    # Remove consecutive underscores
    sanitized = re.sub(r'_+', '_', sanitized)
    # Remove leading/trailing underscores
    sanitized = sanitized.strip('_')
    return sanitized


def get_git_root(path: Path) -> Optional[Path]:
    """
    Find the Git root directory from a given path.
    
    Args:
        path: Starting path to search from.
        
    Returns:
        Path to Git root or None if not in a Git repo.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=path,
            capture_output=True,
            text=True,
            check=True,
        )
        return Path(result.stdout.strip())
    except subprocess.CalledProcessError:
        return None


def parse_pytest_output(output: str) -> List[Dict[str, Any]]:
    """
    Parse pytest output to extract test failures.
    
    Args:
        output: Pytest stdout/stderr output.
        
    Returns:
        List of failure dictionaries.
    """
    failures = []
    
    # Pattern for failed test: test_file.py::test_name FAILED
    failed_pattern = re.compile(r'(.+?)(?:FAILED|ERROR)')
    
    for line in output.split('\n'):
        if 'FAILED' in line or 'ERROR' in line:
            match = failed_pattern.search(line)
            if match:
                failures.append({
                    "test": match.group(1).strip(),
                    "full_line": line.strip(),
                })
    
    return failures


def get_changed_files(repo_path: Path) -> List[str]:
    """
    Get list of changed files in the repository.
    
    Args:
        repo_path: Path to the repository.
        
    Returns:
        List of changed file paths.
    """
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", "HEAD"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
        return [f.strip() for f in result.stdout.split('\n') if f.strip()]
    except subprocess.CalledProcessError:
        return []


def format_error_for_ai(errors: List[Dict[str, Any]]) -> str:
    """
    Format errors into a concise string for AI processing.
    
    Args:
        errors: List of error dictionaries.
        
    Returns:
        Formatted string.
    """
    formatted = []
    for i, error in enumerate(errors, 1):
        formatted.append(
            f"{i}. File: {error.get('file', 'unknown')}, "
            f"Line: {error.get('line', 'unknown')}, "
            f"Message: {error.get('message', 'unknown')}"
        )
    return "\n".join(formatted)


def validate_github_token(token: str) -> bool:
    """
    Validate a GitHub token by making a test API call.
    
    Args:
        token: GitHub token to validate.
        
    Returns:
        True if valid, False otherwise.
    """
    try:
        from github import Github  # type: ignore[import-not-found]
        g = Github(token)
        # Try to get user info
        g.get_user()
        return True
    except Exception:
        return False


def get_repo_info(repo_url: str) -> Dict[str, str]:
    """
    Extract owner and repository name from URL.
    
    Args:
        repo_url: GitHub repository URL.
        
    Returns:
        Dictionary with 'owner' and 'repo' keys.
    """
    match = re.search(r'github\.com[/:]([^/]+)/([^/.]+)', repo_url)
    if match:
        return {
            "owner": match.group(1),
            "repo": match.group(2).replace('.git', ''),
        }
    return {"owner": "", "repo": ""}


# ============================================
# GitHub CLI (gh) Helper Functions
# ============================================

def check_gh_available() -> bool:
    """
    Check if GitHub CLI (gh) is installed.
    
    Returns:
        True if gh is available, False otherwise.
    """
    return shutil.which("gh") is not None


def check_gh_authenticated() -> bool:
    """
    Check if gh CLI is authenticated with GitHub.
    
    Returns:
        True if authenticated, False otherwise.
    """
    try:
        result = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        # If return code is 0, user is authenticated
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def build_github_auth_git_args(token: str) -> List[str]:
    """Build ephemeral git `-c http.extraheader` args without storing tokens in .git/config."""
    if not token:
        return []
    encoded = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    return ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {encoded}"]


def check_push_permission(repo_url: str, token: str) -> Tuple[bool, Optional[str]]:
    """Check whether token has direct push access and return upstream default_branch."""
    if not token or "github.com" not in repo_url:
        return False, None
    info = get_repo_info(repo_url)
    if not info["owner"] or not info["repo"]:
        return False, None
    try:
        from github import Github  # type: ignore[import-not-found]

        g = Github(token, timeout=20)
        repo = g.get_repo(f"{info['owner']}/{info['repo']}")
        default_branch = getattr(repo, "default_branch", None) or "main"
        perms = getattr(repo, "permissions", None)
        can_push = bool(getattr(perms, "push", False) or getattr(perms, "admin", False))
        return can_push, default_branch
    except Exception:
        return False, None


def create_pr_with_gh(
    repo_url: str,
    branch_name: str,
    title: str,
    body: str,
    base_branch: str = "main",
    head_owner: Optional[str] = None,
    draft: bool = False,
) -> Optional[int]:
    """
    Create a pull request using GitHub CLI (gh) without shell quote corruption.
    """
    if not check_gh_available() or not check_gh_authenticated():
        return None

    try:
        info = get_repo_info(repo_url)
        if not info["owner"] or not info["repo"]:
            return None
        repo_full = f"{info['owner']}/{info['repo']}"
        head_ref = f"{head_owner}:{branch_name}" if head_owner else branch_name

        cmd = [
            "gh", "pr", "create",
            "--repo", repo_full,
            "--head", head_ref,
            "--base", base_branch,
            "--title", title,
            "--body", body,
        ]
        if draft:
            cmd.append("--draft")

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            pr_match = re.search(r"/pull/(\d+)", result.stdout)
            if pr_match:
                return int(pr_match.group(1))
            return 1
        print(f"gh pr create failed: {result.stderr}")
        return None
    except subprocess.TimeoutExpired:
        print("gh pr create timed out")
        return None
    except Exception as e:
        print(f"Error creating PR with gh: {e}")
        return None


def fork_repo(repo_url: str, token: str, max_wait_seconds: int = 30) -> Optional[str]:
    """
    Fork repository only when push access is absent, wait with exponential backoff,
    and sync fork's default branch with upstream before returning its clean HTTPS URL.
    """
    info = get_repo_info(repo_url)
    owner, repo_name = info["owner"], info["repo"]
    if not owner or not repo_name:
        return None

    try:
        from github import Github  # type: ignore[import-not-found]

        g = Github(token, timeout=25)
        user = g.get_user()
        original_repo = g.get_repo(f"{owner}/{repo_name}")
        perms = getattr(original_repo, "permissions", None)
        if owner.lower() == user.login.lower() or getattr(perms, "push", False) or getattr(perms, "admin", False):
            return None

        user_fork = None
        try:
            candidate = g.get_repo(f"{user.login}/{repo_name}")
            if getattr(candidate, "fork", False):
                user_fork = candidate
        except Exception:
            user_fork = None

        if user_fork is None:
            original_repo.create_fork()
            waited = 0.0
            delay = 1.0
            while waited < max_wait_seconds:
                time.sleep(delay)
                waited += delay
                try:
                    candidate = g.get_repo(f"{user.login}/{repo_name}")
                    if getattr(candidate, "default_branch", None):
                        user_fork = candidate
                        break
                except Exception:
                    pass
                delay = min(delay * 2.0, max(1.0, max_wait_seconds - waited))

        if user_fork is None:
            return None

        # Best-effort upstream sync so fixes branch off fresh upstream history
        try:
            default_branch = getattr(original_repo, "default_branch", None) or "main"
            user_fork._requester.requestJsonAndCheck(
                "POST",
                f"/repos/{user.login}/{repo_name}/merge-upstream",
                input={"branch": default_branch},
            )
        except Exception:
            pass

        return user_fork.clone_url
    except Exception as e:
        print(f"Error forking repo: {e}")
        return None

