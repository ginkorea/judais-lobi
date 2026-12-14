"""Synthetic HTTP/SSE providers and the existing native recorder only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from types import SimpleNamespace

import pytest

from core.runtime.backends.base import (
    Backend,
    BackendCapabilities,
    CallMetadata,
    capturing,
)
from core.runtime.backends.local_backend import LocalBackend
from core.runtime.backends.openai_backend import OpenAIBackend
from tests.test_host_capture import (
    recorder as recorder,
    isolate_process_capture_state as isolate_process_capture_state,
)


@contextmanager
def provider(models):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body.get("stream"):
                frames = []
                for model in models:
                    chunk = {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "piece"},
                                "finish_reason": None,
                            }
                        ]
                    }
                    if model is not None:
                        chunk["model"] = model
                    frames.append("data: " + json.dumps(chunk) + "\n\n")
                frames.append("data: [DONE]\n\n")
                data = "".join(frames).encode()
                kind = "text/event-stream"
            else:
                chunk = {
                    "choices": [
                        {"message": {"content": "answer"}, "finish_reason": "stop"}
                    ]
                }
                if models[0] is not None:
                    chunk["model"] = models[0]
                data = json.dumps(chunk).encode()
                kind = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01))
    worker.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port) + "/v1"
    finally:
        server.shutdown()
        worker.join(2)
        server.server_close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "models,state",
    [
        (["actual-model"], "reported"),
        ([None], "missing"),
        (["actual-model", "different-model"], "conflict"),
        ([{"unsafe": "object"}], "invalid"),
    ],
)
def test_local_response_identity_is_from_actual_http_not_the_requested_alias(
    recorder, models, state, stream
):
    rec, host = recorder
    with provider(models) as endpoint, capturing() as slot:
        backend = LocalBackend(endpoint=endpoint)
        ask = rec.wrap(
            lambda messages: backend.chat("requested-alias", messages, stream=stream),
            kind="plain",
        )
        got = ask([{"role": "user", "content": "synthetic prompt"}])
        if stream:
            list(got)
    expected = (
        state if stream else ("reported" if models[0] == "actual-model" else state)
    )
    if not stream and state == "conflict":
        expected = "reported"
    response = [value for family, value in host.events if family == "model.reply"][0]
    assert response["response_identity"] == {
        "schema": "judais.response-model/1",
        "state": expected,
        "model": models[0] if expected == "reported" else None,
    }
    assert slot.metadata.model == "requested-alias"
    assert response["reply"]["content"] == (
        "piece" * len(models) if stream else "answer"
    )
    # Existing general telemetry never stores raw response labels.
    assert "actual-model" not in json.dumps(slot.metadata.as_record())
    assert "actual-model" not in repr(slot.metadata)


def test_close_preserves_partial_identity_for_host_interrupted_classification(recorder):
    rec, host = recorder
    with provider(["actual-model", "actual-model"]) as endpoint, capturing():
        backend = LocalBackend(endpoint=endpoint)
        stream = rec.wrap(
            lambda messages: backend.chat("requested-alias", messages, stream=True),
            kind="plain",
        )([])
        next(stream)
        stream.close()
    response = [value for family, value in host.events if family == "model.reply"][0]
    assert response["complete"] is False
    assert response["response_identity"]["model"] == "actual-model"
    assert response["reply"]["content"] == "piece"


def test_gathered_calls_never_read_a_sibling_shared_last_metadata(recorder):
    rec, host = recorder
    barrier = threading.Barrier(2)

    class BackendFixture(Backend):
        @property
        def capabilities(self):
            return BackendCapabilities()

        provider_name = "local"

        def chat(self, model, messages, **kwargs):
            self.start_call_metadata("requested-alias")
            self.report_response_model(model)
            barrier.wait(timeout=5)
            return model + " answer"

    backend = BackendFixture()

    def call(name):
        with capturing():
            return rec.wrap(
                lambda messages: backend.chat(name, messages), kind="plain"
            )([])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(call, ["first-model", "second-model"]))
    assert set(results) == {"first-model answer", "second-model answer"}
    replies = [v for f, v in host.events if f == "model.reply"]
    assert {
        v["response_identity"]["model"]: v["reply"]["content"] for v in replies
    } == {"first-model": "first-model answer", "second-model": "second-model answer"}


def test_missing_channel_does_not_fall_back_to_previous_backend_identity(recorder):
    rec, host = recorder
    with capturing() as slot:
        slot.metadata = CallMetadata().observed_response("previous-model")
        rec.wrap(lambda messages: "first", kind="plain")([])
    rec.wrap(lambda messages: "second", kind="plain")([])
    replies = [v for f, v in host.events if f == "model.reply"]
    assert replies[0]["response_identity"]["model"] == "previous-model"
    assert replies[1]["response_identity"] == {
        "schema": "judais.response-model/1",
        "state": "missing",
        "model": None,
    }


def test_new_call_does_not_reuse_previous_response_even_when_the_new_call_fails():
    class BackendFixture(Backend):
        @property
        def capabilities(self):
            return BackendCapabilities()

        def chat(self, *args, **kwargs):
            raise NotImplementedError

    backend = BackendFixture()
    with capturing():
        backend.start_call_metadata("request-one")
        backend.report_response_model("response-one")
        backend.start_call_metadata("request-two")
        assert backend.last_call_metadata.response_identity()["state"] == "missing"
        assert backend.last_call_metadata.response_identity()["model"] is None


@pytest.mark.parametrize(
    "value",
    [
        [],
        {},
        "x" * 201,
        "https://example.test/private",
        "/private/model",
        "line\nmodel",
    ],
)
def test_malformed_response_is_bounded_without_stringifying_or_hashing(value):
    result = CallMetadata().observed_response(value)
    assert result.response_identity() == {
        "schema": "judais.response-model/1",
        "state": "invalid",
        "model": None,
    }


def test_all_stream_frames_contribute_and_conflicts_remain_sticky():
    result = (
        CallMetadata()
        .observed_response(None)
        .observed_response("one")
        .observed_response("two")
    )
    assert result.observed_response("one").response_identity()["state"] == "conflict"
    assert result.response_identity()["model"] is None
    assert "one" not in json.dumps(result.as_record())


@pytest.mark.parametrize("stream", [False, True])
def test_openai_reads_provider_identity_before_forwarding_unchanged_reply(stream):
    result = SimpleNamespace(
        model="response-model",
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content="answer", tool_calls=[]),
            )
        ],
        usage=None,
    )
    chunk = SimpleNamespace(model="response-model", choices=[], usage=None)
    client = SimpleNamespace(
        base_url="https://example.test",
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kw: iter([chunk]) if kw.get("stream") else result
            )
        ),
    )
    backend = OpenAIBackend(openai_client=client)
    with capturing() as slot:
        got = backend.chat("request-alias", [], stream=stream)
        assert list(got) == [chunk] if stream else got == "answer"
    assert slot.metadata.response_identity()["model"] == "response-model"


@pytest.mark.parametrize("stream", [False, True])
def test_anthropic_response_model_is_read_from_message_start_or_complete_body(stream):
    from core.runtime.backends.anthropic_backend import AnthropicBackend

    payload = {
        "model": "response-model",
        "content": [{"type": "text", "text": "answer"}],
        "stop_reason": "end_turn",
    }
    frames = [
        {"type": "message_start", "message": {"model": "response-model"}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "answer"},
        },
    ]
    client = SimpleNamespace(
        base_url="https://example.test",
        messages=SimpleNamespace(
            create=lambda **kw: iter(frames) if kw.get("stream") else payload
        ),
    )
    with capturing() as slot:
        got = AnthropicBackend(client=client).chat("request-alias", [], stream=stream)
        if stream:
            list(got)
    assert slot.metadata.response_identity()["model"] == "response-model"


@pytest.mark.parametrize("stream", [False, True])
def test_mistral_reads_response_model_without_replacing_the_requested_alias(
    monkeypatch, stream
):
    from core.runtime.backends.mistral_backend import MistralBackend
    from tests.test_backends import _RecordingClient, _StubResponse

    monkeypatch.setenv("MISTRAL_API_KEY", "synthetic-api-key-never-real")
    payload = {
        "model": "response-model",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": "answer"},
                "delta": {"content": "answer"},
            }
        ],
    }
    client = _RecordingClient(
        response=_StubResponse(payload=payload),
        stream_response=_StubResponse(
            lines=["data: " + json.dumps(payload), "data: [DONE]"]
        ),
    )
    with capturing() as slot:
        got = MistralBackend(client=client).chat("request-alias", [], stream=stream)
        if stream:
            list(got)
    assert slot.metadata.response_identity()["model"] == "response-model"
    assert slot.metadata.model == "request-alias"
