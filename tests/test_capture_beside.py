"""The host's recording runs beside a mission: it is complete when the host is
well, and it costs the mission nothing when the host is not."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
from types import SimpleNamespace as NS

import pytest

from core import cli
from core.durable import RunStore
from core.runtime import capture as wire
from core.runtime.capture_beside import BesideCapture, MAX_RECORD_BYTES
from core.runtime.replay import Recorder


class Host:
    """The far end of the socket, answering as a test tells it to."""

    def __init__(self, answer=None):
        self.ours, theirs = socket.socketpair()
        self.fd = theirs.detach()
        self.seen = []
        self._answer = answer or (lambda request: {"status": "saved", "payload": {}})
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while True:
            try:
                request = wire.receive(self.ours)
                self.seen.append(request)
                reply = self._answer(request)
                if reply is None:
                    self.ours.close()
                    return
                wire.send(self.ours, {"schema": wire.SCHEMA, "seq": request["seq"], **reply})
            except Exception:
                return

    @property
    def families(self):
        return [item["family"] for item in self.seen]


@pytest.fixture
def run(tmp_path):
    store = RunStore(tmp_path / "runs")
    return store, store.create().run_id


def mission(store, run_id, beside):
    """One model call, one tool call, one streamed model call."""
    recorder = Recorder(store, run_id, beside=beside)
    calls = []

    class Bus:
        def describe_tool(self, name):
            return {"name": name}

        def dispatch(self, tool, *args, action=None, deadline_s=None, **kwargs):
            calls.append((tool, wire.current_capture_call()))
            return NS(exit_code=0, stdout="rows", stderr="", evidence='{"rows": 3}')

    bus = recorder.bus(Bus())
    recorder.catalogue(bus, ["count"])
    ask = recorder.wrap(lambda messages, **extra: "a reply", kind="mission")
    assert ask([{"role": "user", "content": "how many?"}], temperature=0) == "a reply"
    assert bus.dispatch("count", {"of": "rows"}).stdout == "rows"
    stream = recorder.wrap(lambda messages, **extra: iter(
        NS(choices=[NS(delta=NS(content=part, tool_calls=None))]) for part in ("thr", "ee")), kind="plain")
    assert len(list(stream([{"role": "user", "content": "and?"}]))) == 2
    return calls


def test_the_host_gets_every_request_reply_and_tool_call_whole(run):
    host = Host()
    beside = BesideCapture(f"fd:{host.fd}")
    mission(*run, beside)
    facts = beside.close(5)
    assert facts == {"recorded": 7, "not_recorded": 0, "waiting": 0,
                     "channel": "mission_ended", "reasons": {}}
    assert host.families == ["tool.catalogue", "model.request", "model.reply",
                             "tool.request", "tool.reply", "model.request", "model.reply"]
    body = [item["payload"] for item in host.seen]
    assert body[1]["request"] == {"messages": [{"role": "user", "content": "how many?"}],
                                  "extra": {"temperature": 0}}
    assert body[2]["request"] == body[1]["request"] and body[2]["capture_id"] == body[1]["capture_id"]
    assert body[2]["reply"]["content"] == "a reply" and body[2]["complete"] is True
    assert body[4]["arguments"] == body[3]["arguments"] and body[4]["result"]["structured"] == {"rows": 3}
    assert body[6]["reply"]["content"] == "three"
    assert {item["run_id"] for item in body} == {run[1]}


def test_a_recording_changes_nothing_the_run_keeps_or_the_tool_server_sees(tmp_path):
    kept = []
    for name in ("without", "with"):
        store = RunStore(tmp_path / name)
        run_id = store.create().run_id
        beside = BesideCapture(f"fd:{Host().fd}") if name == "with" else None
        assert mission(store, run_id, beside) == [("count", "")]
        if beside is not None:
            beside.close(5)
        rows = [json.loads(line) for log in ("model.jsonl", "tools.jsonl")
                for line in (store.directory(run_id) / log).read_text().splitlines()]
        for row in rows:
            row.pop("at")
        kept.append(rows)
    assert kept[0] == kept[1]


@pytest.mark.parametrize("descriptor", ["", "fd:", "fd:2", "fd:999999", "synthetic", "file"])
def test_a_channel_that_is_not_there_costs_only_the_recording(run, tmp_path, descriptor):
    if descriptor == "file":
        descriptor = f"fd:{os.open(tmp_path / 'x', os.O_CREAT | os.O_RDWR)}"
    beside = BesideCapture(descriptor)
    mission(*run, beside)
    facts = beside.close()
    assert facts["recorded"] == 0 and facts["reasons"] == {"channel_unavailable": 7}


def test_a_host_that_goes_away_part_way_is_counted_and_the_mission_finishes(run):
    host = Host(lambda request: None if request["seq"] == 3 else {"status": "saved", "payload": {}})
    beside = BesideCapture(f"fd:{host.fd}")
    mission(*run, beside)
    facts = beside.close(5)
    assert facts["recorded"] == 2 and facts["reasons"] == {"channel_closed": 5}


def test_a_refused_record_is_counted_with_its_reason_and_the_next_one_is_still_sent(run):
    def answer(request):
        if request["family"] == "model.request":
            return {"status": "refused", "payload": {"reason": "masks_not_loaded"}}
        if request["family"] == "tool.request":
            return {"status": "refused", "payload": {"reason": "Not A Reason"}}
        return {"status": "saved", "payload": {}}
    host = Host(answer)
    beside = BesideCapture(f"fd:{host.fd}")
    mission(*run, beside)
    facts = beside.close(5)
    assert facts["recorded"] == 4
    assert facts["reasons"] == {"host_refused": 1, "masks_not_loaded": 2}


def test_a_host_that_never_answers_delays_nothing_and_the_end_by_at_most_the_drain(run):
    host = Host(lambda request: time.sleep(60))
    beside = BesideCapture(f"fd:{host.fd}")
    began = time.monotonic()
    mission(*run, beside)
    assert time.monotonic() - began < 2
    ended = time.monotonic()
    facts = beside.close(0.3)
    assert time.monotonic() - ended < 1
    assert facts["recorded"] == 0 and facts["reasons"] == {"mission_ended": 7}


def test_records_are_dropped_and_counted_when_they_do_not_fit():
    host = Host(lambda request: time.sleep(60))
    beside = BesideCapture(f"fd:{host.fd}", max_waiting=3000)
    beside.offer("model.request", {"capture_id": "a", "text": "x" * MAX_RECORD_BYTES})
    for _ in range(5):
        beside.offer("model.request", {"capture_id": "a", "text": "x" * 1000})
    beside.offer("model.request", {"number": float("nan")})
    reasons = beside.facts()["reasons"]
    assert reasons["too_large"] == 1 and reasons["not_json"] == 1 and reasons["host_too_slow"] >= 2
    beside.close(0)


def test_credentials_leave_the_record_before_the_host_sees_it():
    secret = "sk-" + "a1B2" * 12
    host = Host()
    beside = BesideCapture(f"fd:{host.fd}")
    beside.offer("model.request", {"capture_id": "a", "request": {"text": secret}})
    beside.close(5)
    assert host.seen and secret not in json.dumps(host.seen)


def test_the_socket_is_not_inherited_by_anything_the_mission_starts():
    host = Host()
    os.set_inheritable(host.fd, True)
    beside = BesideCapture(f"fd:{host.fd}")
    assert os.get_inheritable(host.fd) is False
    beside.close(0)


def _cli(monkeypatch, *flags, mission):
    monkeypatch.setattr(cli, "_build_agent", lambda cls, args: (NS(), "synthetic"))
    monkeypatch.setattr(cli, "_mission", mission)
    monkeypatch.setattr(sys, "argv", ["tai", "a question", "--mission", *flags])
    return cli._main(object)


def test_the_flag_alone_records_beside_and_reports_once(monkeypatch, capsys):
    host = Host()

    def mission(elf, args, name, style):
        args._beside_capture.offer("model.request", {"capture_id": "a"})
        return "answered"
    assert _cli(monkeypatch, "--capture", f"fd:{host.fd}", mission=mission) == "answered"
    line = [row for row in capsys.readouterr().err.splitlines() if row.startswith("[capture] ")]
    assert len(line) == 1 and json.loads(line[0][10:])["recorded"] == 1
    assert host.families == ["model.request"]


def test_a_mission_with_a_dead_channel_still_answers(monkeypatch, capsys):
    assert _cli(monkeypatch, "--capture", "fd:987654", mission=lambda *a: "answered") == "answered"
    assert '"channel_unavailable"' in capsys.readouterr().err


def test_a_governed_directory_that_cannot_start_leaves_the_mission_running(monkeypatch, capsys, tmp_path):
    governed = tmp_path / "governed"
    monkeypatch.setenv("JUDAIS_LOBI_RUNS", str(governed / "runs"))
    monkeypatch.setenv("JUDAIS_LOBI_MEMORY", "off")
    used = []

    def mission(elf, args, name, style):
        from core.durable import open_run_store
        store = open_run_store()
        used.append(store.root)
        store.create()
        assert getattr(args, "_session_capture", None) is None
        return "answered"
    assert _cli(monkeypatch, "--capture", "fd:987654", "--capture-root", str(governed),
                "--capture-until", "2099-01-01T00:00:00+00:00", mission=mission) == "answered"
    assert '"channel_unavailable"' in capsys.readouterr().err
    assert not governed.exists() and not Path(used[0]).exists()
    assert os.environ["JUDAIS_LOBI_RUNS"] == str(governed / "runs")
    assert os.environ["JUDAIS_LOBI_MEMORY"] == "off"


def test_a_whole_mission_through_the_command_line(tmp_path, monkeypatch, capsys):
    """The real loop and the real local tools, with and without a host."""
    from tests.test_facade import cli_records, write_skill
    streams = []
    host = Host()
    for name, flags in (("plain", ()), ("recorded", ("--capture", f"fd:{host.fd}")),
                        ("dead", ("--capture", "fd:987654"))):
        monkeypatch.setenv("JUDAIS_LOBI_RUNS", str(tmp_path / name))
        records = cli_records("a question", write_skill(tmp_path), *flags)
        streams.append([(item["event"], sorted(item)) for item in records if item["event"] != "mission_started"])
        assert any(item["event"] == "answer" for item in records)
    assert streams[0] == streams[1] == streams[2]
    requests = [item for item in host.families if item == "model.request"]
    assert requests and len(requests) == host.families.count("model.reply")
    assert "tool.request" in host.families and host.families.count("tool.request") == host.families.count("tool.reply")
    lines = [json.loads(row[10:]) for row in capsys.readouterr().err.splitlines() if row.startswith("[capture] ")]
    assert lines[0]["not_recorded"] == 0 and lines[0]["recorded"] == len(host.seen)
    assert lines[1]["recorded"] == 0
