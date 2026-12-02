"""
Structured, secret-scrubbed EVENT emission and sanitization helpers.
"""

import re
import json
import datetime
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple


def sanitize_sensitive_data(
    text: str,
    token: str = "",
    extra_secrets: Iterable[str] = (),
) -> str:
    """Scrub tokens, API keys, and credentialed URLs from text."""
    if not text:
        return ""
    sanitized = text
    for secret in [token, *extra_secrets]:
        if secret:
            sanitized = sanitized.replace(secret, "***")
    sanitized = re.sub(r"https://[^@]+@github\.com", "https://***@github.com", sanitized)
    sanitized = re.sub(r"AUTHORIZATION:\s*basic\s+[A-Za-z0-9+/=]+", "AUTHORIZATION: basic ***", sanitized, flags=re.IGNORECASE)
    sanitized = re.sub(r"ghp_[a-zA-Z0-9]{20,}", "ghp_***", sanitized)
    sanitized = re.sub(r"github_pat_[a-zA-Z0-9_]{20,}", "github_pat_***", sanitized)
    sanitized = re.sub(r"sk-[a-zA-Z0-9_-]{16,}", "sk-***", sanitized)
    sanitized = re.sub(r"gsk_[a-zA-Z0-9_-]{16,}", "gsk_***", sanitized)
    sanitized = re.sub(r"AIza[0-9A-Za-z_-]{20,}", "AIza***", sanitized)
    sanitized = re.sub(r"AQ\.[0-9A-Za-z._-]{20,}", "AQ.***", sanitized)
    return sanitized


def emit_event(
    event_type: str,
    state: Optional[Mapping[str, Any]] = None,
    **fields: Any,
) -> Dict[str, Any]:
    """Emit a redacted `EVENT:<json>` line to stdout for Node worker streaming."""
    payload: Dict[str, Any] = {
        "type": event_type,
        "timestamp": datetime.datetime.now().strftime("%H:%M:%S"),
        **fields,
    }
    if state and "run_id" in state and "run_id" not in payload:
        payload["run_id"] = state["run_id"]

    secrets: Tuple[str, ...] = ()
    if state:
        secrets = (
            str(state.get("token") or ""),
            str(state.get("openai_key") or ""),
            str(state.get("gemini_key") or ""),
            str(state.get("groq_key") or ""),
        )

    serialized = sanitize_sensitive_data(json.dumps(payload), extra_secrets=secrets)
    print(f"EVENT:{serialized}", flush=True)
    return json.loads(serialized)
