"""The reasoning effort a deployment names reaches the request, and nothing else does."""
import pytest

from core.runtime.backends.local_backend import LocalBackend


@pytest.mark.parametrize("value,sent", [
    ("low", "low"), (" High ", "high"), ("", None), ("maximum", None), (None, None)])
def test_effort_is_sent_only_when_it_is_a_known_word(monkeypatch, value, sent):
    if value is None:
        monkeypatch.delenv("JUDAIS_LOBI_REASONING_EFFORT", raising=False)
    else:
        monkeypatch.setenv("JUDAIS_LOBI_REASONING_EFFORT", value)
    seen = {}
    backend = LocalBackend(endpoint="http://127.0.0.1:9/v1")
    monkeypatch.setattr(backend, "_complete", lambda body: seen.update(body) or "ok")
    backend.chat("m", [{"role": "user", "content": "q"}])
    assert seen.get("reasoning_effort") == sent
    backend.chat("m", [{"role": "user", "content": "q"}], reasoning_effort="medium")
    assert seen["reasoning_effort"] == "medium"
