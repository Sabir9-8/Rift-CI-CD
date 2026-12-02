"""
Modern Multi-File LLM Patch Client (google-genai + OpenAI v1+).

Builds traceback + source + test context and requests structured SEARCH/REPLACE
JSON edits or unified diffs instead of fragile single-line replacements.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("rift.llm")


@dataclass
class PatchEdit:
    """Exact search/replace edit targeting a repository-relative file path."""

    file: str
    search: str
    replace: str
    description: str = ""


def _read_numbered_slice(file_path: Path, start_line: int, end_line: int) -> str:
    if not file_path.exists() or not file_path.is_file():
        return ""
    try:
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    lo = max(1, start_line)
    hi = min(len(lines), end_line)
    return "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(lo, hi + 1))


def _safe_repo_path(repo_root: Path, rel_or_abs: str) -> Optional[Path]:
    """Resolve a path strictly inside repo_root; return None if missing or outside."""
    if not rel_or_abs:
        return None
    try:
        root_resolved = repo_root.resolve()
        raw_p = Path(rel_or_abs)
        candidate = raw_p.resolve() if raw_p.is_absolute() else (root_resolved / raw_p).resolve()
        if candidate.is_relative_to(root_resolved) and candidate != root_resolved and candidate.is_file():
            return candidate
    except Exception:
        pass
    return None


def collect_multi_file_context(
    repo_root: Path,
    error: Dict[str, Any],
    max_chars: int = 12000,
) -> str:
    """Gather target source context, imports, failing test code, and traceback frames."""
    sections: List[str] = []
    rel_file = str(error.get("file") or "").replace("\\", "/")
    line_no = int(error.get("line") or 1)

    target_path = _safe_repo_path(repo_root, rel_file)
    if target_path is not None:
        lines_count = len(target_path.read_text(encoding="utf-8", errors="replace").splitlines())
        if lines_count <= 220:
            snippet = _read_numbered_slice(target_path, 1, lines_count)
        else:
            imports_head = _read_numbered_slice(target_path, 1, 30) if line_no > 65 else ""
            body_slice = _read_numbered_slice(target_path, line_no - 60, line_no + 60)
            snippet = f"{imports_head}\n...\n{body_slice}" if imports_head else body_slice
        if snippet:
            sections.append(f"### Target File: {rel_file}\n```python\n{snippet}\n```")

    test_file = error.get("test_file")
    if test_file and str(test_file).replace("\\", "/") != rel_file:
        tf_path = _safe_repo_path(repo_root, str(test_file))
        tf_snippet = _read_numbered_slice(tf_path, 1, 140) if tf_path is not None else ""
        if tf_snippet:
            sections.append(f"### Failing Test File: {test_file}\n```python\n{tf_snippet}\n```")

    traceback_text = str(error.get("traceback") or "")
    if traceback_text:
        sections.append(f"### Traceback\n```\n{traceback_text[:2500]}\n```")
        seen = {rel_file, str(test_file or "")}
        for match in re.finditer(r'File\s+"([^"]+\.py)",\s*line\s+(\d+)', traceback_text):
            raw_p = match.group(1)
            lno = int(match.group(2))
            frame_path = _safe_repo_path(repo_root, raw_p)
            if frame_path is None:
                continue
            rel_extra = str(frame_path.relative_to(repo_root.resolve())).replace("\\", "/")
            if rel_extra in seen:
                continue
            seen.add(rel_extra)
            extra_slice = _read_numbered_slice(frame_path, lno - 25, lno + 25)
            if extra_slice:
                sections.append(f"### Related Traceback Frame: {rel_extra}\n```python\n{extra_slice}\n```")
            if len(seen) >= 4:
                break

    if error.get("bug_type") == "IMPORT":
        for manifest in ("pyproject.toml", "requirements.txt"):
            mp = repo_root / manifest
            if mp.exists():
                sections.append(f"### {manifest}\n```\n{mp.read_text(encoding='utf-8', errors='replace')[:1500]}\n```")
                break

    joined = "\n\n".join(sections)
    return joined[:max_chars]


def _build_repair_prompt(error: Dict[str, Any], context: str) -> str:
    return (
        "You are an expert Python CI/CD repair engineer.\n"
        f"Bug Type: {error.get('bug_type')}\n"
        f"File: {error.get('file')}:{error.get('line')}\n"
        f"Error Message: {error.get('message')}\n"
        f"Failing Test: {error.get('test_name') or 'N/A'}\n\n"
        f"{context}\n\n"
        "Respond ONLY with a JSON array of exact search/replace edits (no prose). "
        "Each item must be:\n"
        '{"file": "relative/path.py", "search": "exact existing snippet", "replace": "fixed snippet", "description": "short reason"}\n'
        "Rules:\n"
        "- The 'search' string MUST match the existing file text verbatim including indentation.\n"
        "- Do NOT include the leading 'line_number: ' prefixes shown above in 'search' or 'replace'.\n"
        "- Include enough surrounding lines in 'search' so it matches uniquely.\n"
        "- Support multi-line or multi-file edits when tests and source files both require fixes.\n"
    )


def _extract_json_payload(cleaned: str) -> Any:
    """Parse JSON from raw text or an embedded JSON array inside prose."""
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("[")
        end = cleaned.rfind("]")
        if start != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise


def parse_patch_response(raw_text: str) -> Tuple[List[PatchEdit], Optional[str]]:
    """Parse JSON SEARCH/REPLACE edit list or unified diff text from LLM output."""
    if not raw_text or not raw_text.strip():
        return [], None

    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json|diff)?\s*\n(.*?)```", cleaned, re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    # 1. Try JSON array or object with `edits`
    try:
        parsed = _extract_json_payload(cleaned)
        if isinstance(parsed, dict) and isinstance(parsed.get("edits"), list):
            parsed = parsed["edits"]
        if isinstance(parsed, list):
            edits: List[PatchEdit] = []
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                fpath = item.get("file")
                search = item.get("search")
                replace = item.get("replace")
                if isinstance(fpath, str) and isinstance(search, str) and isinstance(replace, str) and search:
                    norm_path = fpath.replace("\\", "/")
                    if norm_path.startswith("./"):
                        norm_path = norm_path[2:]
                    edits.append(
                        PatchEdit(
                            file=norm_path,
                            search=search,
                            replace=replace,
                            description=str(item.get("description") or ""),
                        )
                    )
            if edits:
                return edits, None
    except json.JSONDecodeError:
        pass

    # 2. Fallback: unified diff (`--- a/...` / `+++ b/...`)
    if "--- " in cleaned and "+++ " in cleaned and "@@" in cleaned:
        return [], cleaned + ("\n" if not cleaned.endswith("\n") else "")

    return [], None


def _call_google_genai(prompt: str, api_key: str, model_names: List[str]) -> Optional[str]:
    """Invoke active `google-genai` SDK cleanly (AI Studio AIza... and Vertex Express AQ....)."""
    genai = importlib.import_module("google.genai")

    if api_key.startswith("AQ."):
        client = genai.Client(vertexai=True, api_key=api_key)
    else:
        client = genai.Client(api_key=api_key)
    for model_name in model_names:
        try:
            resp = client.models.generate_content(model=model_name, contents=prompt)
            text = getattr(resp, "text", None)
            if text and text.strip():
                return str(text)
        except Exception as exc:
            logger.warning(f"Gemini model {model_name} call failed: {exc}")
    return None


def _call_openai(prompt: str, api_key: str, model_name: str = "gpt-4o-mini") -> Optional[str]:
    """Invoke OpenAI v1+ SDK cleanly."""
    openai_mod = importlib.import_module("openai")
    client = openai_mod.OpenAI(api_key=api_key)
    resp = client.chat.completions.create(
        model=model_name,
        messages=[
            {"role": "system", "content": "Return valid JSON search/replace edits only."},
            {"role": "user", "content": prompt},
        ],
        max_tokens=1500,
        temperature=0.1,
    )
    choices = getattr(resp, "choices", None) or []
    if not choices:
        return None
    message = getattr(choices[0], "message", None)
    return getattr(message, "content", None)


def generate_llm_patches(
    error: Dict[str, Any],
    repo_root: Path,
    openai_key: str = "",
    gemini_key: str = "",
) -> Tuple[List[PatchEdit], Optional[str]]:
    """Generate multi-file structured edits or unified diff from active Gemini or OpenAI SDK."""
    active_gemini = (gemini_key or os.environ.get("GEMINI_API_KEY", "")).strip()
    active_openai = (openai_key or os.environ.get("OPENAI_API_KEY", "")).strip()
    if not active_gemini and not active_openai:
        return [], None

    context = collect_multi_file_context(repo_root, error)
    prompt = _build_repair_prompt(error, context)

    raw_response: Optional[str] = None
    if active_gemini:
        try:
            raw_response = _call_google_genai(
                prompt, active_gemini, ["gemini-2.5-flash", "gemini-2.5-pro"]
            )
        except Exception as exc:
            logger.warning(f"google-genai SDK initialization failed: {exc}")

    if not raw_response and active_openai:
        try:
            raw_response = _call_openai(prompt, active_openai)
        except Exception as exc:
            logger.warning(f"OpenAI patch request failed: {exc}")

    if not raw_response:
        return [], None

    return parse_patch_response(raw_response)
