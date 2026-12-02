"""
Agent State Schema for LangGraph Multi-Agent Workflow.
"""

from typing import TypedDict, List, Dict, Any, Optional


class AgentState(TypedDict, total=False):
    # Run Metadata & Policies
    run_id: str
    workspace_dir: str
    artifacts_dir: str
    sandbox_dir: str
    sandbox_driver: str
    pr_policy: str
    branch_mode: str
    start_monotonic: float

    # Inputs
    repo_url: str
    default_branch: str
    fork_owner: Optional[str]
    team_name: str
    leader_name: str
    branch_name: str
    token: str
    openai_key: str
    gemini_key: str
    groq_key: str
    clone_path: str
    forked_repo_url: Optional[str]
    head_sha: Optional[str]

    # Discovered Codebase Elements
    source_files: List[str]
    test_files: List[str]
    ci_plan: Dict[str, Any]
    skip_dep_install: bool

    # Iterative Healing Loop State
    current_iteration: int
    max_iterations: int
    iteration_history: List[Dict[str, Any]]
    raw_test_output: str
    junit_xml_path: Optional[str]
    ruff_diagnostics: List[Dict[str, Any]]
    ruff_ran: bool
    mypy_output: str

    # Issue Detection & Code Repairs
    detected_errors: List[Dict[str, Any]]
    initial_errors_count: Optional[int]
    fixes_applied: List[Dict[str, Any]]

    # Results & Metrics
    ci_cd_passed: bool
    total_time_seconds: float
    score: Dict[str, Any]
    pr_number: Optional[int]
    pr_url: Optional[str]
    push_success: bool
    error_message: Optional[str]
    results_json_path: Optional[str]
    final_results: Optional[Dict[str, Any]]
