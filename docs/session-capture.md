# Recording a mission

A host that runs `judais --mission` can keep the raw conversation: what the
model was sent, what it answered, and every tool call with its result.

    judais --mission --capture fd:N ...

`N` is one end of a Unix stream socket pair the host made and passed to the
child. Without the flag nothing is recorded and nothing changes.

## Beside the work

The mission copies each record and goes on. One background thread sends it and
reads the host's answer. Nothing waits for the host:

| what happens | what it costs |
| --- | --- |
| the descriptor is not there, or is not a Unix stream socket | no recording |
| the host closes the socket | the records after that |
| the host refuses a record | that record |
| the host falls 64 MiB behind | the records that do not fit |
| a record is over 1 MiB | that record |
| the mission ends with records still waiting | up to 2 seconds, after the answer is out; then the rest |

When the mission ends, one line on stderr gives the count and the reasons:

    [capture] {"channel": "mission_ended", "not_recorded": 2, "reasons": {"too_large": 2}, "recorded": 41, "waiting": 0}

## On the wire

Each frame is a 4-byte big-endian length and that many bytes of UTF-8 JSON, at
most 1 MiB. The child sends

    {"schema": "judais.capture/1", "seq": 1, "operation": "record",
     "family": "model.request", "payload": {...}}

and the host answers each frame, in order, with the same `schema` and `seq`:

    {"schema": "judais.capture/1", "seq": 1, "status": "saved", "payload": {}}

To keep the mission's count honest about a record it did not keep, the host
answers `"status": "refused"` with `{"reason": "some_word"}` and leaves the
socket open.

| family | carries |
| --- | --- |
| `tool.catalogue` | the tools this run was offered |
| `model.request` | `request`: the messages and options |
| `model.reply` | the same `request`, and `reply`: text, tool calls, usage |
| `model.failed` | a call that raised |
| `tool.request` | `tool` and `arguments` |
| `tool.reply` | the same `arguments`, and `result` |
| `tool.failed` | a dispatch that raised |

Every payload has `run_id` and `capture_id`; a request and its reply share
the second. Credentials are taken out before anything is sent. Any other
masking is the host's, before it writes.

A run that keeps no run store (`JUDAIS_LOBI_RUNS=off`) has no recorder, so it
sends nothing.

## A governed directory

With `--capture-root DIRECTORY --capture-until TIME` as well, the mission's own
files (transcript, recording, receipts, task state, memory, approvals, audit)
live in that directory, and each is masked by the host before it is written and
read back only through the host. The descriptor then carries the required
protocol in `core/runtime/capture.py`.

If this cannot start, the mission runs without it, says so on stderr, and keeps
its files in a private directory that is removed at the end. Once started it
cannot be dropped part way: if the host is lost, the run stops, because only
the host can open its files. A host that must never stop a mission uses
`--capture` alone.
