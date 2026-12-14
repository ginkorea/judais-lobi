"""Actual MemoryBank embedding seam; synthetic clients and capture peers only."""
import json
from types import SimpleNamespace as NS

import pytest

from core.memory.bank import MemoryBank
from core.runtime.capture import CaptureUnavailable
from core.runtime.capture_scope import bind_capture
from tests.test_capture_scope import Port, scope_state as scope_state  # noqa: F401


@pytest.fixture
def bank(tmp_path):
    host = Port()
    calls = []
    class Embeddings:
        def create(self, **arguments):
            assert host.events[-1][0] == "embedding.request"
            calls.append(arguments)
            return NS(data=[NS(embedding=[3.0, 4.0])])
    client = NS(embeddings=Embeddings())
    with bind_capture(host, tmp_path / "private") as scope:
        value = MemoryBank(tmp_path / "logical", embedding_client=client)
        yield value, host, calls, scope, client


def test_actual_embedding_request_precedes_execution_and_whole_consumed_vector_is_saved(bank):
    value, host, calls, _, _ = bank
    result = value._embedding("synthetic input")
    assert result is not None and len(calls) == 1
    request, reply = host.events
    assert request[0] == "embedding.request" and reply[0] == "embedding.reply"
    assert request[1]["request"] == reply[1]["request"] == calls[0]
    assert request[1]["capture_id"] == reply[1]["capture_id"]
    assert reply[1]["complete"] is True and reply[1]["reply"] == {"embedding": [3.0, 4.0]}
    assert type(reply[1]["elapsed_ms"]) is int and reply[1]["elapsed_ms"] >= 0


@pytest.mark.parametrize("phase", ["request", "reply", "failed"])
def test_capture_failure_is_not_a_lexical_fallback_or_a_second_invocation(bank, phase):
    value, host, calls, _, client = bank
    host.fail = "embedding." + phase
    if phase == "failed":
        def fail(**arguments):
            calls.append(arguments)
            raise RuntimeError("synthetic-private-backend-error")
        client.embeddings.create = fail
    with pytest.raises(CaptureUnavailable):
        value._embedding("synthetic input")
    assert len(calls) == (phase != "request")
    assert "synthetic-private-backend-error" not in json.dumps(host.events)


def test_backend_outage_records_fixed_failure_and_keeps_the_supported_lexical_path(bank):
    value, host, calls, _, client = bank
    def fail(**arguments):
        calls.append(arguments)
        raise RuntimeError("synthetic-private-backend-error")
    client.embeddings.create = fail
    assert value._embedding("synthetic input") is None
    assert len(calls) == 1 and [kind for kind, _ in host.events] == [
        "embedding.request", "embedding.failed"]
    assert host.events[-1][1]["outcome"] == "failed"
    assert "synthetic-private-backend-error" not in json.dumps(host.events)


@pytest.mark.parametrize("vector", [[], [True], [float("nan")], [float("inf")], [object()]])
def test_unsupported_vector_is_never_stringified_saved_or_used(bank, vector):
    value, host, calls, _, client = bank
    def invoke(**arguments):
        calls.append(arguments)
        return NS(data=[NS(embedding=vector)])
    client.embeddings.create = invoke
    with pytest.raises(CaptureUnavailable):
        value._embedding("synthetic input")
    assert len(calls) == 1
    assert [kind for kind, _ in host.events] == ["embedding.request", "embedding.failed"]


def test_expired_scope_refuses_before_embedding_execution(bank):
    value, host, calls, scope, _ = bank
    scope.budget.deadline = 1
    with pytest.raises(CaptureUnavailable):
        value._embedding("synthetic input")
    assert not calls and not host.events


def test_only_the_consumed_projection_is_read_from_the_sdk_response(bank):
    value, host, calls, _, client = bank
    class Response:
        data = [NS(embedding=[3., 4.])]
        @property
        def transport(self):
            pytest.fail("private SDK transport was inspected")
        def __repr__(self):
            pytest.fail("SDK response was stringified")
    def invoke(**arguments):
        calls.append(arguments)
        return Response()
    client.embeddings.create = invoke
    assert value._embedding("synthetic input") is not None
    assert len(calls) == 1 and host.events[-1][1]["reply"] == {"embedding": [3., 4.]}


def test_existing_bounded_request_matches_the_one_the_backend_received(bank):
    value, host, calls, _, _ = bank
    assert value._embedding("a" * 8500) is not None
    assert calls[0]["input"] == "a" * 8000
    assert host.events[0][1]["request"] == calls[0]


def test_note_write_and_recall_query_both_use_the_recorded_embedding_seam(bank):
    value, host, calls, _, _ = bank
    assert value.add_note("synthetic title", "synthetic body") is not None
    assert value.ranked_notes("synthetic")
    assert len(calls) == 2
    assert [kind for kind, _ in host.events] == ["embedding.request", "embedding.reply"] * 2

@pytest.mark.parametrize("term", ["Synthetic Sensitive", "synthetic-cut-boundary-secret-value"])
def test_full_projection_precedes_the_embedding_input_cut(bank, term):
    value, host, calls, _, _ = bank
    host.names.add(term)
    assert value._embedding("x" * 7990 + term) is not None
    assert term[:8] not in calls[0]["input"]
    assert len(calls[0]["input"]) <= 8000
    assert host.events[0][1]["request"] == calls[0]
