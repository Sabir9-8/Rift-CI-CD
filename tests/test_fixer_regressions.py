import json
import subprocess
from pathlib import Path

from rift.agents.fixer import (
    apply_patch_edits,
    apply_unified_diff,
    code_repair_agent,
)
from types import SimpleNamespace

from rift.llm import (
    PatchEdit,
    _call_google_genai,
    collect_multi_file_context,
    generate_llm_patches,
    parse_patch_response,
)


def _init_git(repo: Path) -> None:
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=repo, check=True)


def test_fixer_never_corrupts_valid_python_constructs_without_llm(tmp_path):
    repo = tmp_path / "edge_repo"
    repo.mkdir()
    _init_git(repo)

    src = (
        "import numpy as np\n\n"
        "def check(val, denom=1, **kw):\n"
        "    if (x := val) > 0:\n"
        "        if kw.get('flag') == True:\n"
        "            return x / denom\n"
        "    return 0\n"
    )
    (repo / "edge.py").write_text(src, encoding="utf-8")
    subprocess.run(["git", "add", "edge.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    state = {
        "clone_path": str(repo),
        "sandbox_dir": str(tmp_path / "sbx"),
        "sandbox_driver": "local_venv",
        "current_iteration": 1,
        "detected_errors": [
            {"file": "edge.py", "line": 1, "bug_type": "LINTING", "message": "Unused import 'np'"},
            {"file": "edge.py", "line": 4, "bug_type": "SYNTAX", "message": "Assignment check"},
            {"file": "edge.py", "line": 6, "bug_type": "LOGIC", "message": "Division edge"},
            {"file": "edge.py", "line": 5, "bug_type": "INDENTATION", "message": "Nested line"},
        ],
        "fixes_applied": [],
        "openai_key": "",
        "gemini_key": "",
    }

    # With no ruff binary or without LLM keys, code_repair_agent must not mangle valid syntax
    code_repair_agent(state)
    assert (repo / "edge.py").read_text(encoding="utf-8") == src


def test_apply_patch_edits_rejects_traversal_and_ambiguous_matches(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\nx = 1\n", encoding="utf-8")

    ok, _, err = apply_patch_edits(
        repo, [PatchEdit(file="../outside.py", search="a", replace="b")]
    )
    assert ok is False
    assert "outside repo" in err

    ok2, _, err2 = apply_patch_edits(
        repo, [PatchEdit(file="app.py", search="x = 1", replace="x = 2")]
    )
    assert ok2 is False
    assert "matched 2 times" in err2


def test_fixer_applies_multifile_llm_patch_and_stages_only_touched_files(monkeypatch, tmp_path):
    repo = tmp_path / "multi_repo"
    repo.mkdir()
    _init_git(repo)

    (repo / "calc.py").write_text(
        "def safe_div(a, b):\n"
        "    return a / b\n",
        encoding="utf-8",
    )
    (repo / "test_calc.py").write_text(
        "from calc import safe_div\n"
        "def test_zero():\n"
        "    assert safe_div(10, 0) == 0\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Create untracked test cache artifact that MUST NOT be staged
    cache_dir = repo / ".pytest_cache"
    cache_dir.mkdir()
    (cache_dir / "README.md").write_text("cache", encoding="utf-8")

    def fake_llm_patches(error, repo_root, openai_key="", gemini_key=""):
        return (
            [
                PatchEdit(
                    file="calc.py",
                    search="def safe_div(a, b):\n    return a / b",
                    replace="def safe_div(a, b):\n    if b == 0:\n        return 0\n    return a / b",
                    description="Guard against zero divisor",
                ),
            ],
            None,
        )

    monkeypatch.setattr("rift.agents.fixer.generate_llm_patches", fake_llm_patches)

    state = {
        "clone_path": str(repo),
        "sandbox_dir": str(tmp_path / "sbx"),
        "sandbox_driver": "local_venv",
        "current_iteration": 1,
        "openai_key": "sk-dummy",
        "gemini_key": "",
        "raw_test_output": "1 failed in 0.05s",
        "ci_plan": {"test_command": ["pytest", "--tb=short", "-q"]},
        "detected_errors": [
            {
                "file": "calc.py",
                "line": 2,
                "bug_type": "LOGIC",
                "message": "ZeroDivisionError: division by zero",
                "test_file": "test_calc.py",
                "test_name": "test_zero",
            }
        ],
        "fixes_applied": [],
    }

    res = code_repair_agent(state)
    assert res["fixes_applied"][0]["status"] == "Fixed"
    assert "if b == 0:" in (repo / "calc.py").read_text(encoding="utf-8")

    show = subprocess.run(
        ["git", "show", "--name-only", "--pretty=format:", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    committed_files = {line.strip() for line in show.stdout.splitlines() if line.strip()}
    assert committed_files == {"calc.py"}
    assert ".pytest_cache/README.md" not in committed_files


def test_fixer_rolls_back_syntax_and_test_regressions(monkeypatch, tmp_path):
    repo = tmp_path / "rollback_repo"
    repo.mkdir()
    _init_git(repo)

    orig_calc = "def add(a, b):\n    return a - b\n"
    (repo / "calc.py").write_text(orig_calc, encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n"
        "def test_sub_pass():\n"
        "    assert add(0, 0) == 0\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # 1. Syntax regression patch must roll back
    monkeypatch.setattr(
        "rift.agents.fixer.generate_llm_patches",
        lambda *a, **k: (
            [PatchEdit(file="calc.py", search="return a - b", replace="return a + (")],
            None,
        ),
    )

    state = {
        "clone_path": str(repo),
        "sandbox_dir": str(tmp_path / "sbx"),
        "sandbox_driver": "local_venv",
        "current_iteration": 1,
        "openai_key": "sk-dummy",
        "gemini_key": "",
        "raw_test_output": "1 failed, 1 passed",
        "ci_plan": {"test_command": ["pytest", "--tb=short", "-q"]},
        "detected_errors": [
            {
                "file": "calc.py",
                "line": 2,
                "bug_type": "LOGIC",
                "message": "AssertionError",
                "test_file": "test_calc.py",
            }
        ],
        "fixes_applied": [],
    }

    res_syn = code_repair_agent(state)
    assert res_syn["fixes_applied"][0]["status"] == "Rejected (Syntax Regression)"
    assert "Syntax regression" in res_syn["fixes_applied"][0]["rollback_reason"]
    assert res_syn["fixes_applied"][0]["failure_reason"] == res_syn["fixes_applied"][0]["rollback_reason"]
    assert (repo / "calc.py").read_text(encoding="utf-8") == orig_calc

    # 2. Test regression patch (increases failures from 1 -> 2) must roll back
    monkeypatch.setattr(
        "rift.agents.fixer.generate_llm_patches",
        lambda *a, **k: (
            [PatchEdit(file="calc.py", search="return a - b", replace="return 999")],
            None,
        ),
    )
    res_reg = code_repair_agent(state)
    assert res_reg["fixes_applied"][0]["status"] == "Rejected (Test Regression)"
    assert "Test failures increased from 1 to 2" in res_reg["fixes_applied"][0]["rollback_reason"]
    assert res_reg["fixes_applied"][0]["failure_reason"] == res_reg["fixes_applied"][0]["rollback_reason"]
    assert (repo / "calc.py").read_text(encoding="utf-8") == orig_calc


def test_parse_patch_response_and_unified_diff_and_context(tmp_path):
    repo = tmp_path / "ctx_repo"
    repo.mkdir()
    _init_git(repo)
    (repo / "mod.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    (repo / "test_mod.py").write_text("from mod import greet\ndef test_g():\n    assert greet() == 'hello'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    ctx = collect_multi_file_context(
        repo,
        {
            "file": "mod.py",
            "line": 2,
            "test_file": "test_mod.py",
            "traceback": 'File "test_mod.py", line 3, in test_g',
        },
    )
    assert "### Target File: mod.py" in ctx
    assert "### Failing Test File: test_mod.py" in ctx

    raw_json = '```json\n[{"file": "mod.py", "search": "return \'hi\'", "replace": "return \'hello\'"}]\n```'
    edits, diff = parse_patch_response(raw_json)
    assert diff is None and len(edits) == 1

    raw_diff = (
        "--- a/mod.py\n"
        "+++ b/mod.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def greet():\n"
        "-    return 'hi'\n"
        "+    return 'hello'\n"
    )
    edits2, diff2 = parse_patch_response(raw_diff)
    assert edits2 == [] and diff2 is not None
    ok, touched, err = apply_unified_diff(repo, diff2)
    assert ok is True, err
    assert (repo / "mod.py").read_text(encoding="utf-8") == "def greet():\n    return 'hello'\n"
    assert touched == [(repo / "mod.py").resolve()]


def test_generate_llm_patches_prefers_modern_google_genai_and_falls_back_to_openai(monkeypatch, tmp_path):
    repo = tmp_path / "llm_repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 'a' + 1\n", encoding="utf-8")

    calls = []

    def fake_genai(prompt, api_key, models):
        calls.append(("gemini", models))
        return json.dumps([{"file": "app.py", "search": "x = 'a' + 1", "replace": "x = 'a' + str(1)"}])

    monkeypatch.setattr("rift.llm._call_google_genai", fake_genai)
    edits, diff = generate_llm_patches(
        {"file": "app.py", "line": 1, "bug_type": "TYPE_ERROR", "message": "TypeError"},
        repo,
        gemini_key="AIzaDummyKey",
        openai_key="sk-DummyKey",
    )
    assert diff is None
    assert len(edits) == 1
    assert calls[0] == ("gemini", ["gemini-2.5-flash", "gemini-2.5-pro"])

    # When Gemini returns None, falls back to OpenAI
    calls.clear()
    monkeypatch.setattr("rift.llm._call_google_genai", lambda *a, **k: None)
    monkeypatch.setattr(
        "rift.llm._call_openai",
        lambda prompt, key: json.dumps([{"file": "app.py", "search": "x = 'a' + 1", "replace": "x = 'a1'"}]),
    )
    edits2, _ = generate_llm_patches(
        {"file": "app.py", "line": 1, "bug_type": "TYPE_ERROR", "message": "TypeError"},
        repo,
        gemini_key="AIzaDummyKey",
        openai_key="sk-DummyKey",
    )
    assert len(edits2) == 1
    assert edits2[0].replace == "x = 'a1'"


def test_parse_patch_response_preserves_dotfiles_and_handles_prose():
    raw = (
        'Here is the fix:\n'
        '[{"file": "./.github/workflows/ci.yml", "search": "a", "replace": "b"}, '
        '{"file": "../escape.py", "search": "x", "replace": "y"}]'
    )
    edits, diff = parse_patch_response(raw)
    assert diff is None
    assert edits[0].file == ".github/workflows/ci.yml"
    assert edits[1].file == "../escape.py"


def test_call_google_genai_enables_vertexai_for_aq_keys(monkeypatch):
    init_calls = []

    class FakeModels:
        def generate_content(self, model, contents):
            return SimpleNamespace(text="ok")

    class FakeClient:
        def __init__(self, **kwargs):
            init_calls.append(kwargs)
            self.models = FakeModels()

    fake_mod = SimpleNamespace(Client=FakeClient)
    monkeypatch.setattr("rift.llm.importlib.import_module", lambda name: fake_mod)

    assert _call_google_genai("hi", "AQ.DummyVertexKey1234567890", ["gemini-2.5-flash"]) == "ok"
    assert init_calls[0] == {"vertexai": True, "api_key": "AQ.DummyVertexKey1234567890"}

    assert _call_google_genai("hi", "AIzaDummyStudioKey1234567890", ["gemini-2.5-flash"]) == "ok"
    assert init_calls[1] == {"api_key": "AIzaDummyStudioKey1234567890"}


def test_fixer_surfaces_zero_fix_diagnostics_and_scrubs_secrets(monkeypatch, tmp_path, capsys):
    repo = tmp_path / "diag_repo"
    repo.mkdir()
    _init_git(repo)
    (repo / "broken.py").write_text("if x = 1\n    pass\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # 1. Missing keys + missing target file -> explicit skip_reason on both
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    base_state = {
        "clone_path": str(repo),
        "sandbox_dir": str(tmp_path / "sbx"),
        "sandbox_driver": "local_venv",
        "current_iteration": 1,
        "openai_key": "",
        "gemini_key": "",
        "detected_errors": [
            {"file": "broken.py", "line": 1, "bug_type": "SYNTAX", "message": "SyntaxError: invalid syntax"},
            {"file": "missing.py", "line": 1, "bug_type": "SYNTAX", "message": "SyntaxError: missing"},
        ],
        "fixes_applied": [],
    }
    res_no_key = code_repair_agent(base_state)
    by_file = {f["file"]: f for f in res_no_key["fixes_applied"]}
    assert by_file["broken.py"]["status"] == "Failed"
    assert "No LLM API key provided" in by_file["broken.py"]["skip_reason"]
    assert by_file["missing.py"]["status"] == "Failed"
    assert "not found" in by_file["missing.py"]["skip_reason"]

    out = capsys.readouterr().out
    event_line = [ln for ln in out.splitlines() if ln.startswith("EVENT:")][-1]
    evt = json.loads(event_line[6:])
    assert evt["type"] == "PATCH_APPLIED"
    assert evt["fixes_count"] == 0
    assert evt["failed_count"] == 2
    assert len(evt["diagnostics"]) == 2

    # 2. Gemini SDK exception leaking an AQ. token + OpenAI empty response -> redacted llm_error
    secret_aq = "AQ.SecretVertexToken1234567890"
    secret_sk = "sk-SecretOpenAIToken1234567890"

    def fail_genai(*a, **k):
        raise RuntimeError(f"403 Unauthorized for key={secret_aq}")

    monkeypatch.setattr("rift.llm._call_google_genai", fail_genai)
    monkeypatch.setattr("rift.llm._call_openai", lambda *a, **k: None)
    capsys.readouterr()

    state_sdk_err = {
        **base_state,
        "gemini_key": secret_aq,
        "openai_key": secret_sk,
        "detected_errors": [
            {"file": "broken.py", "line": 1, "bug_type": "SYNTAX", "message": "SyntaxError: invalid syntax"}
        ],
    }
    res_err = code_repair_agent(state_sdk_err)
    row = res_err["fixes_applied"][0]
    assert row["status"] == "Failed"
    assert "403 Unauthorized" in row["llm_error"]
    assert secret_aq not in row["llm_error"]
    assert secret_sk not in row["llm_error"]
    event_out = capsys.readouterr().out
    assert secret_aq not in event_out
    assert secret_sk not in event_out

    # 3. Unparseable LLM output -> identifies provider and unparseable output
    monkeypatch.setattr("rift.llm._call_openai", lambda *a, **k: "Sorry, cannot fix that.")
    state_unparseable = {
        **base_state,
        "openai_key": secret_sk,
        "detected_errors": [
            {"file": "broken.py", "line": 1, "bug_type": "SYNTAX", "message": "SyntaxError: invalid syntax"}
        ],
    }
    res_unparse = code_repair_agent(state_unparseable)
    row_u = res_unparse["fixes_applied"][0]
    assert row_u["provider_used"] == "openai:gpt-4o-mini"
    assert "Unparseable response" in row_u["llm_error"]

    # 4. Non-matching SEARCH/REPLACE block -> records apply failure reason
    monkeypatch.setattr(
        "rift.llm._call_openai",
        lambda *a, **k: json.dumps([{"file": "broken.py", "search": "nonexistent_code", "replace": "if x == 1:"}]),
    )
    res_nomatch = code_repair_agent(state_unparseable)
    row_nm = res_nomatch["fixes_applied"][0]
    assert row_nm["provider_used"] == "openai:gpt-4o-mini"
    assert "Search block matched 0 times" in row_nm["failure_reason"]


def test_call_groq_and_fixer_groq_only_repair(monkeypatch, tmp_path):
    init_calls = []

    class FakeCompletions:
        def create(self, model, messages, max_tokens, temperature):
            init_calls.append({"model": model})
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps([
                                {
                                    "file": "broken.py",
                                    "search": "if x = 1:\n    pass",
                                    "replace": "if x == 1:\n    pass",
                                }
                            ])
                        )
                    )
                ]
            )

    class FakeOpenAIClient:
        def __init__(self, **kwargs):
            init_calls.append(kwargs)
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr("rift.llm.importlib.import_module", lambda name: SimpleNamespace(OpenAI=FakeOpenAIClient))

    repo = tmp_path / "groq_repo"
    repo.mkdir()
    _init_git(repo)
    (repo / "broken.py").write_text("if x = 1:\n    pass\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    state = {
        "clone_path": str(repo),
        "sandbox_dir": str(tmp_path / "sbx"),
        "sandbox_driver": "local_venv",
        "current_iteration": 1,
        "openai_key": "",
        "gemini_key": "",
        "groq_key": "gsk_DummyGroqKey1234567890",
        "detected_errors": [
            {"file": "broken.py", "line": 1, "bug_type": "SYNTAX", "message": "SyntaxError: invalid syntax"}
        ],
        "fixes_applied": [],
    }

    res = code_repair_agent(state)
    row = res["fixes_applied"][0]
    assert row["status"] == "Fixed"
    assert row["provider_used"] == "groq:llama-3.3-70b-versatile"
    assert init_calls[0] == {
        "api_key": "gsk_DummyGroqKey1234567890",
        "base_url": "https://api.groq.com/openai/v1",
    }
    assert init_calls[1] == {"model": "llama-3.3-70b-versatile"}
    assert "if x == 1:" in (repo / "broken.py").read_text(encoding="utf-8")
