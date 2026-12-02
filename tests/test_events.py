import json

from rift.events import emit_event


def test_emit_event_redacts_secrets_and_formats_json(capsys):
    state = {
        "run_id": "run-evt-9",
        "token": "ghp_superSecretEventToken1234567890",
        "openai_key": "sk-superSecretOpenAiKey1234567890",
        "gemini_key": "AIzaSySuperSecretGeminiKey1234567890",
        "groq_key": "gsk_superSecretGroqKey1234567890",
    }

    emitted = emit_event(
        "STAGE_STARTED",
        state=state,
        stage="analyze_repo",
        detail=(
            "cloned https://ghp_superSecretEventToken1234567890@github.com/o/r "
            "with sk-superSecretOpenAiKey1234567890, gsk_superSecretGroqKey1234567890, and AQ.Ab8RN6DummyVertexKey1234567890"
        ),
    )

    out = capsys.readouterr().out.strip()
    assert out.startswith("EVENT:")
    parsed = json.loads(out[6:])
    assert parsed["type"] == "STAGE_STARTED"
    assert parsed["run_id"] == "run-evt-9"
    assert parsed == emitted
    assert "ghp_superSecretEventToken1234567890" not in out
    assert "sk-superSecretOpenAiKey1234567890" not in out
    assert "gsk_superSecretGroqKey1234567890" not in out
    assert "AQ.Ab8RN6DummyVertexKey1234567890" not in out
    assert "https://***@github.com/o/r" in out
