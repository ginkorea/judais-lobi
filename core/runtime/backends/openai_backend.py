# core/runtime/backends/openai_backend.py — OpenAI SDK wrapper

import os
from typing import Any, Dict, Iterator, List

from openai import OpenAI

from core.runtime.backends.base import (
    Backend,
    BackendCapabilities,
    ToolCallAccumulator,
    Usage,
    tool_calls_from,
)
from core.runtime.backends import state


class OpenAIBackend(Backend):
    #: The word :class:`core.unified_client.UnifiedClient` routes on.
    provider_name = "openai"

    def __init__(self, openai_client=None):
        # The SDK client is built at the FIRST call, not here, and the key
        # is demanded then. A backend is constructed for every run — a
        # `--replay`, which never asks a model, included — and "no key"
        # is a fact about asking, not about existing. CI proved the
        # difference: a replay of a recorded run died on a machine with no
        # OPENAI_API_KEY before it had read a byte of the recording.
        self._client = openai_client
        self.last_usage = None
        self.last_tool_calls = []

    @property
    def client(self):
        """The SDK client, built on first use; the key is demanded here."""
        if self._client is None:
            key = os.getenv("OPENAI_API_KEY")
            if not key:
                raise RuntimeError("Missing OPENAI_API_KEY")
            self._client = OpenAI(api_key=key)
        return self._client

    @client.setter
    def client(self, value):
        self._client = value

    def chat(self, model: str, messages: List[Dict], stream: bool = False,
             *, json_schema: Any = None, **extra: Any):
        """Create a chat completion, returning content or a stream of chunks.

        ``**extra`` reaches ``chat.completions.create`` verbatim — it is
        where ``tools``, ``tool_choice``, ``parallel_tool_calls`` and
        ``response_format`` travel, all of them ordinary parameters of
        that call.  Nothing is added when the caller passes nothing: the
        request this backend has always sent is still the request it sends.

        ``json_schema`` is the one of those that goes through a door
        rather than through ``**extra``:
        :meth:`~core.runtime.backends.base.Backend.constrained_response_format`
        checks the capability and builds the envelope, and what comes back
        is passed as the SDK's own ``response_format`` keyword.  Absent, it
        adds nothing — and a caller that would rather write the parameter
        out itself still can, because ``response_format`` in ``**extra``
        was never taken away.

        Native tool calls come back on :attr:`last_tool_calls` rather than
        in the return value, which stays a ``str`` (or an iterator) for
        every caller that has ever read it.

        What the model itself is doing goes out on the third side
        channel — :meth:`~core.runtime.backends.base.Backend.report_state`
        — and for a hosted provider that is a short story: ``asking``,
        then ``loaded``, unless the SDK raises, in which case the status
        it carries is read through
        :func:`~core.runtime.backends.policy.state_for_status` so that a
        429 says ``queued`` rather than ``failed``.  No first-byte alarm
        here, unlike the local backend: a hosted endpoint does not load
        weights while you wait, and the wait this repo could not explain
        was never theirs.
        """
        # Asked BEFORE anything is cleared or sent: a schema this backend
        # may not be asked for is a refusal about the request and not a
        # call that happened.
        constrained = self.constrained_response_format(json_schema)
        if constrained is not None:
            extra["response_format"] = constrained
        # Cleared FIRST: a call that raises must not leave the previous
        # call's numbers — or its decisions — standing, or a ledger counts
        # them twice and a runner dispatches a tool nobody asked for.
        self.last_usage = None
        self.last_tool_calls = []
        self.report_state(state.ASKING, model=model)
        self.start_call_metadata(model, None)
        try:
            self.start_call_metadata(model, str(getattr(self.client, "base_url", "")))
            if stream:
                return self._track(self.client.chat.completions.create(
                    model=model, messages=messages, stream=True, **extra
                ), model)
            result = self.client.chat.completions.create(
                model=model, messages=messages, **extra)
        except Exception as exc:
            self.report_failure(exc, model=model)
            raise
        self.report_response_model(getattr(result, "model", None))
        self.report_state(state.LOADED,
                          model=str(getattr(result, "model", "") or model))
        self.last_usage = Usage.from_payload(getattr(result, "usage", None))
        self.report_stop(getattr(result.choices[0], "finish_reason", None) if result.choices else None)
        message = result.choices[0].message
        self.last_tool_calls = tool_calls_from(
            getattr(message, "tool_calls", None))
        return message.content

    def _track(self, chunks: Any, model: str = "") -> Iterator[Any]:
        """Pass every chunk through, keeping the last usage any of them carried.

        The SDK's own iterator is what a caller has always received, so
        this yields its objects untouched — ``core.cli`` walks
        ``chunk.choices[0].delta.content`` and must not learn a second
        shape.  What it adds is the ``finally``: usage rides the last
        frame, and a consumer that abandons the stream still leaves
        behind whatever the provider had reported by then.

        Nothing is *requested* here.  The OpenAI API sends a usage frame
        on a streamed completion only when asked with
        ``stream_options``, and adding that to every streamed call would
        change the request this backend has always sent.  The local
        backend, which serves this repo's own endpoints, does ask; see
        :meth:`~core.runtime.backends.local_backend.LocalBackend.chat`.

        A streamed tool call is read the same way and on the same
        schedule.  Its arguments arrive as a JSON string in pieces across
        many frames, so there is nothing to publish until the last one:
        the accumulator folds each frame's ``delta.tool_calls`` in, and
        the ``finally`` puts the reassembled calls on
        ``last_tool_calls`` — including for a consumer that walks away,
        who then sees exactly the calls that had fully arrived.
        """
        seen = None
        calls = ToolCallAccumulator()
        arrived = False
        try:
            for chunk in chunks:
                self.report_response_model(getattr(chunk, "model", None))
                if not arrived:
                    # The first frame is the provider answering. Said here
                    # rather than where the stream was opened, because the
                    # SDK returns its iterator before the first token.
                    arrived = True
                    self.report_state(
                        state.LOADED,
                        model=str(getattr(chunk, "model", "") or model))
                found = Usage.from_payload(getattr(chunk, "usage", None))
                if found is not None:
                    seen = found
                for choice in getattr(chunk, "choices", None) or []:
                    if getattr(choice, "finish_reason", None):
                        self.report_stop(choice.finish_reason)
                    delta = getattr(choice, "delta", None)
                    calls.add(getattr(delta, "tool_calls", None))
                yield chunk
        except Exception as exc:
            self.report_failure(exc, model=model)
            raise
        finally:
            self.last_usage = seen
            self.last_tool_calls = calls.result()

    @property
    def capabilities(self) -> BackendCapabilities:
        """What the OpenAI API does, which is all of it.

        ``parallel_tool_calls`` and ``tool_choice="required"`` are both
        documented parameters of ``chat.completions.create`` and both are
        honoured by the models this backend is pointed at, so they are
        declared here rather than probed — there is no endpoint to ask.

        ``supports_json_schema`` is declared on the same grounds:
        ``response_format={"type": "json_schema", …}`` is a documented
        parameter of that same call, and the API enforces the schema
        during decoding rather than asking the model to please comply.
        The one thing a caller must know is the shape that surface
        accepts — the root of a strict schema is an **object**, never a
        bare array — and that is the compiling caller's business, not
        this backend's; see
        :func:`core.eval.extraction.proposition_schema`, which compiles to
        the shape both this provider and a local server take.
        """
        return BackendCapabilities(
            supports_streaming=True,
            supports_json_mode=True,
            supports_json_schema=True,
            supports_tool_calls=True,
            supports_parallel_tool_calls=True,
            supports_tool_choice_required=True,
            max_context_tokens=None,
            max_output_tokens=None,
        )
