"""Synthetic socket peers only; no native client logs or model backends."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import socket
import struct
import threading

import pytest

from core.runtime.capture import (
    CaptureUnavailable, MAX_FRAME_BYTES, SCHEMA, SocketCapture, decode, encode,
    receive, send,
)


@pytest.fixture(autouse=True)
def isolate_process_capture_state():
    from core.runtime import capture_scope
    previous = capture_scope._ACTIVE, capture_scope._REQUIRED
    try:
        yield
    finally:
        capture_scope._ACTIVE, capture_scope._REQUIRED = previous


@pytest.fixture
def channel():
    peer, child = socket.socketpair()
    capture = SocketCapture(f"fd:{child.detach()}", timeout_s=1.0)
    try:
        yield capture, peer
    finally:
        capture.close(); peer.close()


def reply(request, **changes):
    return {"schema":SCHEMA,"seq":request["seq"],"status":"saved",
            "payload":{"content":"[masked]"},**changes}


def test_acknowledgement_returns_host_projection_and_keeps_operations_distinct(channel):
    capture,peer=channel; seen=[]
    def host():
        for status in ("saved","projected"):
            request=receive(peer);seen.append(request)
            send(peer,reply(request,status=status))
    worker=threading.Thread(target=host);worker.start()
    try:
        assert capture.record("model.request",{"content":"synthetic secret"})=={"content":"[masked]"}
        assert capture.project("native.meta",{"content":"synthetic source"})=={"content":"[masked]"}
    finally:worker.join(2)
    assert not worker.is_alive()
    assert [r["seq"] for r in seen]==[1,2]
    assert [r["operation"] for r in seen]==["record","project"]
    assert all(set(r)=={"schema","seq","operation","family","payload"} for r in seen)
    assert seen[0]["payload"]=={"content":"synthetic secret"}


@pytest.mark.parametrize("changes",[
    {"schema":"other"},{"seq":True},{"seq":2},{"status":"projected"},
    {"status":"refused"},{"payload":[]},{"unexpected":"synthetic secret"},
])
def test_bad_acknowledgement_fuses_the_channel_before_another_request(channel,changes):
    capture,peer=channel
    def host():send(peer,reply(receive(peer),**changes))
    worker=threading.Thread(target=host);worker.start()
    try:
        with pytest.raises(CaptureUnavailable) as error:capture.record("model.request",{})
        assert "synthetic secret" not in str(error.value)
        with pytest.raises(CaptureUnavailable):capture.record("tool.request",{})
        assert peer.recv(1)==b""
    finally:worker.join(2)
    assert not worker.is_alive()


@pytest.mark.parametrize("wire",[
    b'{"a":1,"a":2}',b'{"nested":{"b":1,"b":2}}',b'{"a":NaN}',
    b'{"a":Infinity}',b'[]',b'null',b'"synthetic secret"',b'\xff',b'',
])
def test_strict_frames_refuse_ambiguous_or_non_json_documents(wire):
    with pytest.raises(CaptureUnavailable) as error:decode(wire)
    assert "synthetic secret" not in str(error.value)


@pytest.mark.parametrize("value",[
    {1:"synthetic secret"},{"a":object()},{"a":float("nan")},
    {"a":float("inf")},{"a":"x"*(MAX_FRAME_BYTES+1)},
])
def test_strict_encoder_never_uses_default_str_or_unbounded_fields(value):
    with pytest.raises(CaptureUnavailable) as error:encode(value)
    assert "synthetic secret" not in str(error.value)


def test_oversized_reply_is_refused_without_reading_its_body(channel):
    capture,peer=channel
    def host():
        receive(peer);peer.sendall(struct.pack("!I",MAX_FRAME_BYTES+1))
    worker=threading.Thread(target=host);worker.start()
    try:
        with pytest.raises(CaptureUnavailable):capture.record("model.request",{})
        assert peer.recv(1)==b""
    finally:worker.join(2)
    assert not worker.is_alive()


def test_oversized_request_sends_nothing_and_fuses(channel):
    capture,peer=channel
    with pytest.raises(CaptureUnavailable):capture.record("model.request",{"a":"x"*(MAX_FRAME_BYTES+1)})
    assert peer.recv(1)==b""


def test_no_acknowledgement_is_failure_not_permission_to_continue(channel):
    capture,peer=channel
    with pytest.raises(CaptureUnavailable):capture.record("model.request",{})
    request=receive(peer)
    assert request["family"]=="model.request"
    with pytest.raises(CaptureUnavailable):capture.record("tool.request",{})
    assert peer.recv(1)==b""


def test_parallel_calls_keep_payload_and_acknowledgement_paired(channel):
    capture,peer=channel;sequences=[]
    def host():
        for _ in range(12):
            request=receive(peer);sequences.append(request["seq"])
            send(peer,reply(request,payload=request["payload"]))
    worker=threading.Thread(target=host);worker.start()
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda n:capture.record("model.request",{"n":n}),range(12)))
    finally:worker.join(2)
    assert not worker.is_alive() and sequences==list(range(1,13))
    assert results==[{"n":n} for n in range(12)]


@pytest.mark.parametrize("descriptor",["fd:0","fd:1","fd:2","fd:-1","127.0.0.1:80","fd:secret"])
def test_only_an_explicit_non_stdio_descriptor_is_accepted(descriptor):
    with pytest.raises(CaptureUnavailable) as error:SocketCapture(descriptor)
    assert descriptor not in str(error.value)


def test_non_unix_socket_is_refused_and_closed():
    child=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
    descriptor=child.detach()
    with pytest.raises(CaptureUnavailable):SocketCapture(f"fd:{descriptor}")
    with pytest.raises(OSError):socket.socket(fileno=descriptor)


class Host:
    def __init__(self, fail=""):
        self.events=[];self.fail=fail;self.seals=[];self.log_heads={};self.log_pending={}

    def _log_projection(self,family,payload):
        if family=="native.log":
            from core.runtime.captured_log import canonical
            import hashlib
            key=(payload["kind"],payload["stream_id"])
            old=self.log_heads.get(key,{"seq":0,"sha256":"","bytes":0})
            raw=canonical(payload)
            self.log_pending[key]={"seq":payload["seq"],"sha256":hashlib.sha256(raw).hexdigest(),
                "bytes":old["bytes"]+len(raw)+1}
        return payload

    def seal(self,family,payload):
        if family=="native.log":
            key=(payload["kind"],payload["stream_id"])
            head=self.log_pending.pop(key)
            assert head["sha256"]==payload["sha256"]
            self.log_heads[key]=head
        self.seals.append((family,dict(payload)))
        return {"sha256":payload["sha256"]}

    def authorize(self,family,payload):
        if getattr(self,"closed",False):raise CaptureUnavailable()
        from datetime import datetime,timedelta,timezone
        if family=="native.log":
            head=self.log_heads.get((payload["kind"],payload["stream_id"]))
            if head is None and payload["create"]:head={"seq":0,"sha256":"","bytes":0}
            return {"allowed":True,"head":dict(head),
                "expires_at":(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()} if head is not None else {"allowed":False}
        for saved_family,seal in reversed(self.seals):
            if saved_family==family and all(seal.get(k)==v for k,v in payload.items() if v):
                return {"allowed":True,"sha256":seal["sha256"],
                    "expires_at":(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()}
        return {"allowed":False}

    def read(self,family,payload):
        from datetime import datetime,timedelta,timezone
        if family=="native.memory":
            from core.runtime.captured_log import canonical
            import hashlib
            key=tuple(payload[k] for k in ("kind","bank_id","item_id"))
            latest=next((seal for saved_family,seal in reversed(self.seals)
                if saved_family==family and tuple(seal[k] for k in ("kind","bank_id","item_id"))==key),None)
            if latest is None or latest["sha256"]!=hashlib.sha256(canonical(payload)).hexdigest():
                raise CaptureUnavailable()
            value=self.project(family,payload)["record"]
            return {"record":value,"expires_at":(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()}
        assert family=="native.recording"
        families={"model.reply"} if payload["kind"]=="model" else {"tool.reply","tool.catalogue"}
        rows=[v for k,v in self.events if k in families and v.get("run_id")==payload["run_id"]]
        if payload["item"]:
            rows=[v for v in rows if v["capture_id"]==payload["item"]]
        elif payload["after"]:
            index=next(i for i,v in enumerate(rows) if v["capture_id"]==payload["after"])
            rows=rows[index+1:]
        value=json.loads(json.dumps(rows[0]).replace("Synthetic Sensitive","[masked]")) if rows else None
        return {"value":value,"expires_at":(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()}

    def record(self, family, payload):
        self.events.append((family,decode(encode(payload))))
        if family==self.fail:raise OSError("synthetic secret")
        return json.loads(json.dumps(payload).replace("Synthetic Sensitive","[masked]"))


@pytest.fixture
def recorder(tmp_path):
    from core.durable import RunStore
    from core.runtime.replay import Recorder
    store=RunStore(tmp_path/"runs");run=store.create();host=Host()
    return Recorder(store,run.run_id,capture=host),host


def test_model_request_is_saved_whole_before_backend_and_snapshot_cannot_mutate(recorder):
    rec,host=recorder
    messages=[{"role":"system","content":"Synthetic Sensitive persona"},
              {"role":"user","content":[{"type":"text","text":"original"}]}]
    tools=[{"type":"function","function":{"name":"synthetic_tool","parameters":{}}}]
    def ask(actual,**extra):
        assert host.events[0][0]=="model.request"
        request=host.events[0][1]["request"]
        assert request=={"messages":messages,"extra":{"tools":tools,"temperature":0}}
        actual[1]["content"][0]["text"]="mutated"
        return "Synthetic Sensitive answer"
    assert rec.wrap(ask,kind="mission")(messages,tools=tools,temperature=0)=="Synthetic Sensitive answer"
    assert [family for family,_ in host.events]==["model.request","model.reply"]
    stored=json.loads(rec.model_path.read_text())
    assert stored["request"]["messages"][1]["content"][0]["text"]=="original"
    assert "Synthetic Sensitive" not in rec.model_path.read_text()
    assert stored["complete"] is True
    assert host.events[0][1]["capture_id"]==stored["capture_id"]


def test_unsaved_model_request_never_executes(recorder):
    rec,host=recorder;host.fail="model.request";calls=[]
    with pytest.raises(CaptureUnavailable) as error:
        rec.wrap(lambda *a,**k:calls.append(a),kind="plain")([{"role":"user","content":"go"}])
    assert not calls and not rec.model_path.exists()
    assert "synthetic secret" not in str(error.value)


def test_unsaved_model_reply_is_withheld_without_retrying_model(recorder):
    rec,host=recorder;host.fail="model.reply";calls=[]
    def ask(*a,**k):calls.append(a);return "synthetic answer"
    with pytest.raises(CaptureUnavailable):rec.wrap(ask,kind="mission")([])
    assert len(calls)==1 and not rec.model_path.exists()


def test_backend_failure_keeps_request_and_fixed_failure_record(recorder):
    rec,host=recorder
    def ask(*a,**k):raise RuntimeError("synthetic secret")
    with pytest.raises(RuntimeError):rec.wrap(ask,kind="mission")([])
    assert [family for family,_ in host.events]==["model.request","model.failed"]
    assert "synthetic secret" not in json.dumps(host.events)


def test_streamed_frames_are_saved_before_yield_and_interruption_is_partial(recorder):
    from types import SimpleNamespace as NS
    rec,host=recorder
    frames=[NS(choices=[NS(delta=NS(content="part",tool_calls=None))]),
            NS(choices=[NS(delta=NS(content="two",tool_calls=None))])]
    result=rec.wrap(lambda *a,**k:iter(frames),kind="mission")([])
    assert next(result) is frames[0]
    assert [family for family,_ in host.events]==["model.request","model.frame"]
    result.close()
    reply=json.loads(rec.model_path.read_text())
    assert reply["complete"] is False and reply["reply"]["content"]=="part"
    assert host.events[-1][0]=="model.reply"


def test_unsaved_stream_frame_is_not_yielded(recorder):
    from types import SimpleNamespace as NS
    rec,host=recorder;host.fail="model.frame"
    frame=NS(choices=[NS(delta=NS(content="private",tool_calls=None))])
    result=rec.wrap(lambda *a,**k:iter([frame]),kind="mission")([])
    with pytest.raises(CaptureUnavailable):next(result)
    assert json.loads(rec.model_path.read_text())["reply"]["content"]==""
    assert json.loads(rec.model_path.read_text())["complete"] is False


class Bus:
    def __init__(self,host):self.host=host;self.calls=[]
    def dispatch(self,name,*args,**kwargs):
        from types import SimpleNamespace as NS
        assert self.host.events[-1][0]=="tool.request"
        self.calls.append((name,args,kwargs))
        kwargs["query"]["nested"]="mutated"
        return NS(exit_code=0,stdout="Synthetic Sensitive rendered",stderr="",
                  evidence={"typed":[1,2],"content":"Synthetic Sensitive evidence"})


def test_tool_request_precedes_dispatch_and_typed_result_is_saved_before_return(recorder):
    rec,host=recorder;native=Bus(host);bus=rec.bus(native)
    result=bus.dispatch("synthetic_tool",query={"nested":"original"})
    assert result.evidence["typed"]==[1,2]
    assert [family for family,_ in host.events]==["tool.request","tool.reply"]
    stored=json.loads(rec.tools_path.read_text())
    assert stored["arguments"]["kwargs"]["query"]["nested"]=="original"
    assert stored["result"]["structured"]["typed"]==[1,2]
    assert "Synthetic Sensitive" not in rec.tools_path.read_text()
    assert stored["capture_id"]==host.events[0][1]["capture_id"]


@pytest.mark.parametrize("family,expected_calls",[("tool.request",0),("tool.reply",1)])
def test_required_tool_capture_failure_never_retries_or_delivers(recorder,family,expected_calls):
    rec,host=recorder;host.fail=family;native=Bus(host)
    with pytest.raises(CaptureUnavailable):rec.bus(native).dispatch("synthetic_tool",query={"nested":"original"})
    assert len(native.calls)==expected_calls
    assert not rec.tools_path.exists()


def test_non_json_tool_result_is_never_stringified(recorder):
    from types import SimpleNamespace as NS
    rec,host=recorder;seen=[]
    class Unknown:
        def __str__(self):seen.append("called");return "synthetic secret"
    class BadBus:
        def dispatch(self,*a,**k):return NS(exit_code=0,stdout=Unknown(),stderr="",evidence=None)
    with pytest.raises(CaptureUnavailable):rec.bus(BadBus()).dispatch("synthetic_tool")
    assert not seen and not rec.tools_path.exists()


def test_native_catalogue_contains_only_names_offered_to_the_agent(recorder):
    rec,host=recorder
    class Described:
        def describe_tool(self,name):return {"name":name,"description":"Synthetic Sensitive description"}
    rec.catalogue(Described(),["offered"])
    assert [x["name"] for x in host.events[0][1]["catalogue"]]==["offered"]
    assert "Synthetic Sensitive" not in rec.tools_path.read_text()



def test_cli_capture_wrapper_closes_the_channel_on_failure(monkeypatch,capsys,tmp_path):
    from types import SimpleNamespace as NS
    from core import cli
    from core.runtime import capture as module
    seen=[]
    class Port:
        def __init__(self,descriptor):seen.append(("opened",descriptor))
        def close(self):seen.append(("closed",))
        def record(self,*args):pytest.fail("unexpected model/tool record")
        def project(self,family,payload):
            assert family=="native.protocol"
            seen.append(("protocol",))
            return dict(payload)
    def run(elf,args,name,style):
        assert isinstance(args._session_capture,Port)
        raise RuntimeError("synthetic failure")
    monkeypatch.setattr(module,"SocketCapture",Port)
    monkeypatch.setattr(cli,"_mission",run)
    with pytest.raises(SystemExit) as error:cli._run_mission(None,NS(capture="fd:synthetic",capture_root=str(tmp_path/"private")),"test","cyan")
    assert error.value.code==1 and "synthetic failure" in capsys.readouterr().err
    assert seen==[("opened","fd:synthetic"),("protocol",),("closed",)]


def test_cli_capture_flag_refuses_chat_before_building_agent(monkeypatch,capsys):
    import sys
    from core import cli
    monkeypatch.setattr(sys,"argv",["tai","synthetic message","--capture","fd:0"])
    def forbidden(*args):pytest.fail("capture chat built an agent")
    monkeypatch.setattr(cli,"_build_agent",forbidden)
    with pytest.raises(SystemExit) as error:cli._main(object)
    assert error.value.code==2
    assert "mission host channel" in capsys.readouterr().err



class ProjectedHost(Host):
    def __init__(self, fail=""):
        super().__init__();self.projected=[];self.fail_project=fail;self.mask="Synthetic Sensitive"

    def project(self,family,payload):
        self.projected.append(family)
        if family==self.fail_project or family=="native.log" and self.fail_project=="native."+payload["kind"]:
            raise OSError("synthetic secret")
        return self._log_projection(family,json.loads(json.dumps(payload).replace(self.mask,"[masked]")))


def test_native_meta_events_are_projected_before_storage_and_not_recorded_as_agent_io(tmp_path):
    import stat
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host)
    run=runs.create(meta={"objective":"Synthetic Sensitive prompt"})
    runs.append(run.run_id,{"event":"answer","answer":"Synthetic Sensitive answer"})
    assert not host.events
    assert {"native.meta","native.event"}<=set(host.projected)
    assert "Synthetic Sensitive" not in runs.meta_path(run.run_id).read_text()
    assert "Synthetic Sensitive" not in runs.log_path(run.run_id).read_text()
    assert runs.records(run.run_id)[0]["answer"]=="[masked] answer"
    assert stat.S_IMODE(runs.root.stat().st_mode)==0o700
    assert stat.S_IMODE(runs.directory(run.run_id).stat().st_mode)==0o700
    assert stat.S_IMODE(runs.log_path(run.run_id).stat().st_mode)==0o600


def test_native_readback_applies_current_projection_without_rewriting_source(tmp_path):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host)
    run=runs.create(meta={"objective":"newly protected name"})
    runs.append(run.run_id,{"event":"answer","answer":"newly protected name"})
    before=runs.log_path(run.run_id).read_bytes()
    host.mask="newly protected name"
    assert runs.meta(run.run_id).meta["objective"]=="[masked]"
    assert runs.records(run.run_id)[0]["answer"]=="[masked]"
    assert runs.log_path(run.run_id).read_bytes()==before


def test_failed_native_projection_does_not_write_a_partial_sensitive_record(tmp_path):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    host.fail_project="native.event"
    with pytest.raises(CaptureUnavailable) as error:runs.append(run.run_id,{"event":"answer","answer":"synthetic secret"})
    assert runs.log_path(run.run_id).read_bytes()==b""
    assert "synthetic secret" not in str(error.value)


@pytest.mark.parametrize("field",["run_id","last_seq"])
def test_native_projection_cannot_silently_change_store_identity(tmp_path,field):
    from core.durable import RunStore
    host=ProjectedHost()
    def project(family,payload):return {**payload,field:"changed"}
    host.project=project;runs=RunStore(tmp_path/"runs",capture=host)
    with pytest.raises(CaptureUnavailable):runs.create(meta={"objective":"Synthetic Sensitive"})
    assert not list(runs.root.rglob("meta.json"))


@pytest.mark.parametrize("kind",["public","symlink"])
def test_required_capture_refuses_an_unsafe_native_root(tmp_path,kind):
    from core.durable import RunStore
    root=tmp_path/"runs"
    if kind=="public":root.mkdir(mode=0o755)
    else:
        target=tmp_path/"target";target.mkdir(mode=0o700);root.symlink_to(target,target_is_directory=True)
    with pytest.raises(CaptureUnavailable):RunStore(root,capture=ProjectedHost())


def test_required_native_event_projection_failure_is_not_swallowed_or_printed(tmp_path,capsys):
    from core.durable import RunStore
    from core.runtime.mission import persist_record
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    host.fail_project="native.event"
    with pytest.raises(CaptureUnavailable) as error:persist_record(runs,run.run_id,{"event":"answer","answer":"synthetic secret"})
    assert "synthetic secret" not in str(error.value)
    assert "synthetic secret" not in capsys.readouterr().err
    assert runs.log_path(run.run_id).read_bytes()==b""


def test_task_checkpoint_is_projected_before_digest_and_readback(tmp_path):
    import hashlib
    from core.durable import RunStore
    from core.runtime.task_state import TaskCheckpoint
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    checkpoints=TaskCheckpoint(runs)
    document={"version":1,"source_run_id":run.run_id,"body":"Synthetic Sensitive task"}
    digest=checkpoints.save(run.run_id,document,export=True)
    path=runs.directory(run.run_id)/"task-states"/(digest+".json")
    raw=path.read_bytes()
    assert hashlib.sha256(raw).hexdigest()==digest and b"Synthetic Sensitive" not in raw
    assert checkpoints.load(run.run_id,digest)["body"]=="[masked] task"
    assert host.projected.count("native.task")==host.projected.count("native.task.read")==1 and not host.events


def test_native_store_never_stringifies_unknown_metadata(tmp_path):
    from core.durable import RunStore
    seen=[]
    class Unknown:
        def __str__(self):seen.append(True);return "synthetic secret"
    runs=RunStore(tmp_path/"runs",capture=ProjectedHost())
    with pytest.raises(CaptureUnavailable):runs.create(meta={"body":Unknown()})
    assert not seen and not list(runs.root.rglob("meta.json"))



def archived_result(runs,run_id,*,name="Synthetic Sensitive",tool="synthetic_tool"):
    from core.runtime.results import MissionResultStore
    from core.runtime.receipt_checkpoint import ReceiptCheckpoint
    result=MissionResultStore().record(tool,{"query":name},text=name,
                                      evidence=json.dumps({"name":name,"count":3}))
    archive=ReceiptCheckpoint(runs,run_id)
    reference=archive.save(result,index=1)
    event={"receipt":reference,"index":1,"call":0,"branch":"","handle":result.handle,
           "tool":result.tool,"exit_code":result.exit_code,"quoted_history":False,
           "redacted_receipt":result.redacted}
    return archive,reference,event


def test_native_receipt_is_projected_before_hash_and_marks_changed_content(tmp_path):
    import hashlib
    from core.durable import RunStore
    runs=RunStore(tmp_path/"runs",capture=ProjectedHost());run=runs.create()
    archive,reference,event=archived_result(runs,run.run_id)
    path=runs.directory(run.run_id)/"receipts"/(reference["id"]+".json")
    raw=path.read_bytes()
    assert hashlib.sha256(raw).hexdigest()==reference["sha256"]
    assert b"Synthetic Sensitive" not in raw and reference["redacted"] is True
    restored=archive.load(event)
    assert restored.receipt is not None and restored.receipt.redacted
    assert restored.receipt.arguments["query"]=="[masked]"
    assert json.loads(restored.receipt.evidence)["count"]==3
    assert restored.notice


def test_native_receipt_readback_reprojects_after_original_digest_binding(tmp_path):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    archive,reference,event=archived_result(runs,run.run_id,name="newly protected name")
    path=runs.directory(run.run_id)/"receipts"/(reference["id"]+".json")
    before=path.read_bytes();assert reference["redacted"] is False
    host.mask="newly protected name"
    restored=archive.load(event)
    assert restored.receipt is not None and restored.receipt.redacted
    assert restored.receipt.text=="[masked]" and restored.notice
    assert path.read_bytes()==before


def test_native_receipt_projection_failure_never_writes_original_content(tmp_path):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    host.fail_project="native.receipt"
    with pytest.raises(CaptureUnavailable):archived_result(runs,run.run_id)
    assert not (runs.directory(run.run_id)/"receipts").exists()


def test_native_receipt_cannot_rebind_a_masked_tool_identity(tmp_path):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    with pytest.raises(CaptureUnavailable):archived_result(runs,run.run_id,tool="Synthetic Sensitive")
    assert not (runs.directory(run.run_id)/"receipts").exists()



def test_native_history_projection_precedes_digest_and_current_readback(tmp_path):
    import hashlib
    from core.durable import RunStore
    from core.runtime import history_checkpoint as history
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    turns=[{"role":"user","content":"Synthetic Sensitive question"},
           {"role":"assistant","content":"newly protected answer"}]
    history.save(runs,run.run_id,turns)
    path=runs.directory(run.run_id)/history.FILENAME;raw=path.read_bytes()
    meta=runs.meta(run.run_id).meta
    assert meta[history.META_KEY]["sha256"]==hashlib.sha256(raw).hexdigest()
    assert b"Synthetic Sensitive" not in raw and meta[history.META_KEY]["redacted"]
    host.mask="newly protected answer"
    loaded,notice=history.load(runs,run.run_id,meta)
    assert loaded[0]["content"]=="[masked] question"
    assert loaded[1]["content"]=="[masked]" and notice
    assert path.read_bytes()==raw and not host.events


def test_native_history_projection_failure_leaves_no_raw_history(tmp_path):
    from core.durable import RunStore
    from core.runtime import history_checkpoint as history
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    host.fail_project="native.history"
    with pytest.raises(CaptureUnavailable):history.save(runs,run.run_id,[{"role":"user","content":"Synthetic Sensitive"}])
    assert not (runs.directory(run.run_id)/history.FILENAME).exists()



def test_optional_reasoning_and_topology_journals_use_native_projection(tmp_path):
    from core.durable import RunStore
    from core.runtime.cognition import open_shadow, read_reasoning, REASONING_LOG, GRAPH_LOG
    from core.runtime.capture_scope import bind_capture
    host=ProjectedHost()
    with bind_capture(host,tmp_path/"private"):
        runs=RunStore(tmp_path/"ignored",capture=host);run=runs.create()
        shadow=open_shadow(runs,run.run_id,compiling=True,graphing=True)
        shadow.receipt("Synthetic Sensitive","r1",'{"records":5}')
        shadow.close_step()
        directory=runs.directory(run.run_id)
        assert shadow.observations>0 and (directory/GRAPH_LOG).exists()
        assert "Synthetic Sensitive" not in (directory/REASONING_LOG).read_text()
        assert "Synthetic Sensitive" not in (directory/GRAPH_LOG).read_text()
        assert "native.log" in host.projected and not host.events
        header,events,_=read_reasoning(directory/REASONING_LOG,project=runs.project_native)
        assert header is not None and events


def test_optional_journal_projection_failure_cannot_write_raw_header(tmp_path):
    from core.durable import RunStore
    from core.runtime.cognition import open_shadow, REASONING_LOG
    from core.runtime.capture_scope import bind_capture
    host=ProjectedHost()
    with bind_capture(host,tmp_path/"private"):
        runs=RunStore(tmp_path/"ignored",capture=host);run=runs.create()
        host.fail_project="native.cognition"
        with pytest.raises(CaptureUnavailable):open_shadow(runs,run.run_id,compiling=True)
        assert not (runs.directory(run.run_id)/REASONING_LOG).exists()



@pytest.mark.parametrize("value", ["Synthetic Sensitive", "synthetic-unshaped-runtime-capability"])
def test_model_progress_never_saves_sensitive_content_or_argument_fragments(value):
    from types import SimpleNamespace as NS
    from core.runtime.replay import _capture_frame
    for cut in range(1,len(value)):
        for piece in (value[:cut],value[cut:]):
            frame=NS(choices=[NS(delta=NS(content=piece,
                tool_calls=[NS(function=NS(arguments=piece))]))])
            projected=_capture_frame(frame)
            assert projected=={"choices":[{"content_bytes":len(piece.encode()),"tool_call_fragments":1}]}
            assert all(type(count) is int for item in projected["choices"] for count in item.values())


def test_model_reply_is_still_captured_whole_after_progress_metadata(recorder):
    from types import SimpleNamespace as NS
    rec,host=recorder
    frames=[NS(choices=[NS(delta=NS(content=piece,tool_calls=None))])
            for piece in ("Synthetic Sen","sitive")]
    assert list(rec.wrap(lambda *a,**k:iter(frames),kind="mission")([]))==frames
    progress=[payload["frame"] for family,payload in host.events if family=="model.frame"]
    assert progress==[{"choices":[{"content_bytes":13,"tool_call_fragments":0}]},
                      {"choices":[{"content_bytes":6,"tool_call_fragments":0}]}]
    reply=json.loads(rec.model_path.read_text())
    assert reply["complete"] is True and reply["reply"]["content"]=="[masked]"
    assert host.events[-1][1]["reply"]["content"]=="Synthetic Sensitive"


def test_model_progress_never_stringifies_an_opaque_delta():
    from types import SimpleNamespace as NS
    from core.runtime.replay import _capture_frame
    class Opaque:
        def __str__(self):pytest.fail("opaque frame content stringified")
    with pytest.raises(CaptureUnavailable):
        _capture_frame(NS(choices=[NS(delta=NS(content=Opaque(),tool_calls=None))]))


class PointerHost(ProjectedHost):
    def __init__(self, change=""):
        super().__init__()
        self.change = change
        self.pointers = []

    def project(self, family, payload):
        clean = super().project(family, payload)
        if family == "native.task" and "sha256" in payload:
            self.pointers.append(json.loads(json.dumps(payload)))
            if self.change == "failure":
                raise OSError("synthetic pointer secret")
            if self.change:
                clean[self.change] = "synthetic changed locator"
        return clean


def pointer_context(tmp_path, host):
    from core.durable import RunStore
    from core.runtime.results import MissionResultStore
    from core.runtime.task_state import TaskContext, TaskScope
    runs = RunStore(tmp_path / "runs", capture=host)
    run = runs.create()
    context = TaskContext(TaskScope("person-" + "1" * 24, "th_" + "2" * 16))
    context.begin("Synthetic current objective", MissionResultStore(), runs=runs, run_id=run.run_id)
    return context, runs


def test_task_export_projects_the_complete_pointer_without_recording_agent_io(tmp_path):
    host = PointerHost()
    context, runs = pointer_context(tmp_path, host)
    pointer = context.export_handoff()
    assert host.pointers == [pointer.as_record()]
    assert set(host.pointers[0]) == {"version", "scope", "source_run_id", "sha256"}
    path = runs.directory(context.run_id) / "task-states" / (pointer.sha256 + ".json")
    import hashlib
    assert hashlib.sha256(path.read_bytes()).hexdigest() == pointer.sha256
    assert not host.events


@pytest.mark.parametrize("field", ["version", "scope", "source_run_id", "sha256", "failure"])
def test_task_export_never_returns_a_changed_or_unprojected_locator(tmp_path, field):
    host = PointerHost(field)
    context, runs = pointer_context(tmp_path, host)
    with pytest.raises(CaptureUnavailable) as error:
        context.export_handoff()
    assert host.pointers
    assert "synthetic" not in str(error.value)
    assert not host.events
    # Already saved immutable work survives a refused pointer export.
    assert list((runs.directory(context.run_id) / "task-states").glob("*.json"))


@pytest.mark.parametrize("change", ["", "sha256", "failure"])
def test_actual_cli_checks_pointer_before_atomic_publication(tmp_path, monkeypatch, capsys, change):
    from datetime import datetime,timedelta,timezone
    from core.runtime import capture as module
    from tests.test_facade import cli_elf, run_cli, write_skill
    host = PointerHost(change)
    monkeypatch.setattr(module,"SocketCapture",lambda *args:host)
    monkeypatch.setattr(host,"close",lambda:None,raising=False)
    root=tmp_path/"private"
    monkeypatch.setenv("JUDAIS_LOBI_RUNS",str(root/"runs"))
    mock, _ = cli_elf()
    target = root / "next.json"
    history = tmp_path / "history.json"
    history.write_text("[]")
    argv = ("Synthetic request", "--mission", "--skill", write_skill(tmp_path),
            "--capture","fd:synthetic","--capture-root",str(root),"--capture-until",
            (datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),
            "--history", str(history),
            "--task-owner", "person-" + "1" * 24, "--task-thread", "th_" + "2" * 16,
            "--task-state-out", str(target))
    if change:
        with pytest.raises(SystemExit) as error:
            run_cli(mock, *argv)
        assert error.value.code == 1
        assert not target.exists()
        assert "synthetic pointer secret" not in capsys.readouterr().err
    else:
        run_cli(mock, *argv)
        assert json.loads(target.read_text()) == host.pointers[-1]
        assert target.stat().st_mode & 0o777 == 0o600
    assert len(host.pointers) == 1


def test_cli_owned_path_flags_are_json_before_required_capture(tmp_path):
    from types import SimpleNamespace
    from core.cli import _run_meta_flags
    from core.runtime.capture import encode
    skill, history = tmp_path / "skill.md", tmp_path / "history.json"
    flags = _run_meta_flags(SimpleNamespace(skill=[skill], history=history))
    assert flags["skill"] == [str(skill)]
    assert flags["history"] == str(history)
    assert json.loads(encode(flags)) == flags


def test_cli_flag_normalization_never_stringifies_unknown_objects(tmp_path):
    from types import SimpleNamespace
    from core.cli import _run_meta_flags
    from core.durable import RunStore
    class PrivateObject:
        def __str__(self):
            pytest.fail("unknown flag object stringified")
    flags = _run_meta_flags(SimpleNamespace(skill=[PrivateObject()]))
    runs = RunStore(tmp_path / "runs", capture=ProjectedHost())
    with pytest.raises(CaptureUnavailable):
        runs.create(meta={"flags":flags})
    assert not list(runs.root.rglob("meta.json"))


def test_checkpoint_denial_happens_before_opening_the_original(tmp_path,monkeypatch):
    from core.runtime.task_state import TaskCheckpoint
    host=PointerHost();context,runs=pointer_context(tmp_path,host)
    pointer=context.export_handoff()
    monkeypatch.setattr(host,'authorize',lambda *args:{'allowed':False})
    opened=[]
    def refuse_open(*args,**kwargs):
        opened.append(True)
        raise AssertionError('an unauthorized original was opened')
    monkeypatch.setattr(os,'open',refuse_open)
    with pytest.raises(ValueError,match='Prior native checkpoint unavailable'):
        TaskCheckpoint(runs).load(pointer.source_run_id,pointer.sha256)
    assert not opened


def test_checkpoint_seal_failure_keeps_the_previous_original(tmp_path,monkeypatch):
    from core.runtime.task_state import TaskCheckpoint
    host=PointerHost();context,runs=pointer_context(tmp_path,host)
    path=runs.directory(context.run_id)/'task-state.json';before=path.read_bytes()
    document=context._document();document['state']['objective']='Synthetic replacement'
    monkeypatch.setattr(host,'seal',lambda *args:{'sha256':'0'*64})
    with pytest.raises(CaptureUnavailable):TaskCheckpoint(runs).save(context.run_id,document)
    assert path.read_bytes()==before


def test_checkpoint_authorization_binds_original_bytes_and_distinguishes_slots(tmp_path):
    from core.runtime.task_state import TaskCheckpoint
    host=PointerHost();context,runs=pointer_context(tmp_path,host)
    initial=context.state.objective
    context.state.objective='Synthetic exported state'
    pointer=context.export_handoff();checkpoints=TaskCheckpoint(runs)
    assert checkpoints.load(context.run_id)['state']['objective']==initial
    assert checkpoints.load(context.run_id,pointer.sha256)['state']['objective']=='Synthetic exported state'
    path=runs.directory(context.run_id)/'task-states'/(pointer.sha256+'.json')
    path.write_text('{}')
    with pytest.raises(ValueError,match='task checkpoint unavailable'):
        checkpoints.load(context.run_id,pointer.sha256)


@pytest.mark.parametrize('damage',['symlink','hardlink','fifo','directory','public'])
def test_checkpoint_reads_refuse_unsafe_originals_after_authorization(tmp_path,damage):
    from core.runtime.task_state import TaskCheckpoint
    host=PointerHost();context,runs=pointer_context(tmp_path,host)
    pointer=context.export_handoff()
    path=runs.directory(context.run_id)/'task-states'/(pointer.sha256+'.json')
    saved=tmp_path/'saved-checkpoint'
    if damage=='hardlink':os.link(path,saved)
    elif damage=='public':path.chmod(0o644)
    else:
        path.rename(saved)
        if damage=='symlink':path.symlink_to(saved)
        elif damage=='fifo':os.mkfifo(path)
        else:path.mkdir(mode=0o700)
    with pytest.raises(CaptureUnavailable):
        TaskCheckpoint(runs).load(context.run_id,pointer.sha256)



def test_history_source_denial_happens_before_original_file_open(tmp_path,monkeypatch):
    from core.durable import RunStore
    from core.runtime import history_checkpoint as history
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    history.save(runs,run.run_id,[{"role":"user","content":"Synthetic Sensitive history"}])
    meta=runs.meta(run.run_id).meta
    host.seals.clear()
    def forbidden(*args,**kwargs):pytest.fail("denied history file opened")
    monkeypatch.setattr(runs,"read_native_file",forbidden)
    assert history.load(runs,run.run_id,meta)==([],history.UNAVAILABLE)


def test_failed_history_seal_never_publishes_an_original(tmp_path,monkeypatch):
    from core.durable import RunStore
    from core.runtime import history_checkpoint as history
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    previous=host.seal
    def refuse(family,payload):
        if family=="native.history":raise OSError("fixture unavailable")
        return previous(family,payload)
    monkeypatch.setattr(host,"seal",refuse)
    with pytest.raises(CaptureUnavailable):
        history.save(runs,run.run_id,[{"role":"user","content":"Synthetic Sensitive history"}])
    assert not (runs.directory(run.run_id)/history.FILENAME).exists()
    assert runs.meta(run.run_id).meta[history.META_KEY]["state"]=="pending"


@pytest.mark.parametrize("damage",["symlink","hardlink","fifo","directory","public","changed"])
def test_authorized_history_rejects_unsafe_or_changed_originals(tmp_path,damage):
    import os
    from core.durable import RunStore
    from core.runtime import history_checkpoint as history
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    history.save(runs,run.run_id,[{"role":"user","content":"Synthetic Sensitive history"}])
    meta=runs.meta(run.run_id).meta
    path=runs.directory(run.run_id)/history.FILENAME
    if damage=="hardlink":os.link(path,tmp_path/"history-copy")
    elif damage=="public":path.chmod(0o644)
    elif damage=="changed":path.write_text("{}")
    else:
        original=tmp_path/"history-original";path.rename(original)
        if damage=="symlink":path.symlink_to(original)
        elif damage=="fifo":os.mkfifo(path)
        else:path.mkdir()
    try:
        value,notice=history.load(runs,run.run_id,meta)
    except CaptureUnavailable:
        return
    assert value==[] and notice==history.UNAVAILABLE



@pytest.mark.parametrize("field,value",[("sha256",None),("sha256",""),("sha256","G"*64),
    ("version",True),("turns",-1)])
def test_malformed_history_locator_never_opens_or_poison_a_capture_port(tmp_path,monkeypatch,field,value):
    from core.durable import RunStore
    from core.runtime import history_checkpoint as history
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    history.save(runs,run.run_id,[{"role":"user","content":"Synthetic Sensitive history"}])
    meta=runs.meta(run.run_id).meta
    meta[history.META_KEY][field]=value
    def forbidden(*args,**kwargs):pytest.fail("invalid local locator reached the host or original")
    monkeypatch.setattr(host,"authorize",forbidden)
    monkeypatch.setattr(runs,"read_native_file",forbidden)
    assert history.load(runs,run.run_id,meta)==([],history.UNAVAILABLE)


@pytest.mark.parametrize("action",["meta","list","update","save","touch","append"])
def test_metadata_source_denial_precedes_every_original_read(tmp_path,monkeypatch,action):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host)
    run=runs.create(meta={"objective":"Synthetic Sensitive original"})
    host.seals.clear()
    def forbidden(*args,**kwargs):pytest.fail("denied metadata opened")
    monkeypatch.setattr(runs,"read_native_file",forbidden)
    def invoke():
        if action=="meta":return runs.meta(run.run_id)
        if action=="list":return runs.list()
        if action=="update":return runs.update_meta(run.run_id,objective="new")
        if action=="save":return runs.save(run)
        if action=="touch":return runs.touch(run.run_id)
        return runs.append(run.run_id,{"event":"answer","text":"new"})
    if action=="list":assert invoke()==[]
    else:
        with pytest.raises(ValueError,match="Prior native checkpoint unavailable"):invoke()


@pytest.mark.parametrize("damage",["changed","symlink","hardlink","fifo","directory","public"])
def test_metadata_authorization_rejects_changed_or_unsafe_originals(tmp_path,damage):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    path=runs.meta_path(run.run_id)
    if damage=="changed":path.write_text("{}")
    elif damage=="hardlink":os.link(path,tmp_path/"meta-link")
    elif damage=="public":path.chmod(0o644)
    else:
        saved=tmp_path/"saved-meta";path.rename(saved)
        if damage=="symlink":path.symlink_to(saved)
        elif damage=="fifo":os.mkfifo(path)
        else:path.mkdir(mode=0o700)
    with pytest.raises((CaptureUnavailable,ValueError)):runs.meta(run.run_id)


def test_metadata_seal_failure_keeps_the_last_published_original(tmp_path,monkeypatch):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);run=runs.create()
    before=runs.meta_path(run.run_id).read_bytes()
    monkeypatch.setattr(host,"seal",lambda *args:{"sha256":"0"*64})
    with pytest.raises(CaptureUnavailable):runs.update_meta(run.run_id,objective="Synthetic replacement")
    assert runs.meta_path(run.run_id).read_bytes()==before


def test_metadata_list_uses_current_masks_without_rewriting_the_original(tmp_path):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host)
    run=runs.create(meta={"objective":"newly protected name"})
    before=runs.meta_path(run.run_id).read_bytes();host.mask="newly protected name"
    assert runs.list()[0].meta["objective"]=="[masked]"
    assert runs.meta_path(run.run_id).read_bytes()==before
    assert "native.meta.read" in host.projected


def test_metadata_list_propagates_a_broken_authority_channel(tmp_path,monkeypatch):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host);runs.create()
    def broken(*args):raise OSError("synthetic private diagnostic")
    monkeypatch.setattr(host,"authorize",broken)
    with pytest.raises(CaptureUnavailable) as fault:runs.list()
    assert "synthetic private diagnostic" not in str(fault.value)



def transcript(tmp_path):
    from core.durable import RunStore
    host=ProjectedHost();runs=RunStore(tmp_path/"runs",capture=host)
    run=runs.create()
    runs.append(run.run_id,{"event":"answer","text":"first text"})
    runs.append(run.run_id,{"event":"answer","text":"Later protected excerpt"})
    return host,runs,run.run_id


def test_transcript_frontier_binds_every_frame_and_preserves_public_envelopes(tmp_path):
    import hashlib
    host,runs,run=transcript(tmp_path)
    raw=runs.log_path(run).read_bytes();lines=raw.splitlines();previous=""
    for seq,line in enumerate(lines,1):
        row=json.loads(line)
        assert row["run_id"]==run and row["seq"]==seq and row["previous_sha256"]==previous
        previous=hashlib.sha256(line).hexdigest()
    assert runs.meta(run).log_head=={"sha256":previous,"bytes":len(raw)}
    assert [v["seq"] for v in runs.since(run,1)]==[2]
    assert all(set(v)=={"seq","at","record"} for v in runs.since(run))
    assert runs.records(run)[1]["text"]=="Later protected excerpt"
    assert "native.event.read" in host.projected and not host.events


@pytest.mark.parametrize("method",["since","records","follow"])
def test_denied_transcript_never_opens_an_original(tmp_path,monkeypatch,method):
    host,runs,run=transcript(tmp_path);host.seals.clear()
    def forbidden(*args,**kwargs):pytest.fail("source-denied original opened")
    monkeypatch.setattr(runs,"read_native_file",forbidden)
    with pytest.raises(ValueError,match="Prior native checkpoint unavailable"):
        value=getattr(runs,method)(run)
        if method=="follow":next(value)


@pytest.mark.parametrize("damage",["same-size","drop","duplicate","reorder","splice","malformed","tail","torn"])
def test_captured_transcript_corruption_never_returns_a_partial_batch(tmp_path,damage):
    host,runs,run=transcript(tmp_path);path=runs.log_path(run);raw=path.read_bytes();lines=raw.splitlines(keepends=True)
    if damage=="same-size":changed=raw.replace(b"first text",b"other text")
    elif damage=="drop":changed=lines[1]
    elif damage=="duplicate":changed=raw+lines[-1]
    elif damage=="reorder":changed=b"".join(reversed(lines))
    elif damage=="splice":
        other=runs.create();runs.append(other.run_id,{"event":"answer","text":"first text"})
        runs.append(other.run_id,{"event":"answer","text":"Later protected excerpt"})
        changed=runs.log_path(other.run_id).read_bytes()
    elif damage=="malformed":changed=b"!"+raw[1:]
    elif damage=="tail":changed=raw+b"unpublished tail\n"
    else:changed=raw[:-1]
    path.write_bytes(changed)
    with pytest.raises((ValueError,CaptureUnavailable)):runs.since(run)


def test_unpublished_tail_is_rejected_before_any_transcript_byte_read(tmp_path,monkeypatch):
    host,runs,run=transcript(tmp_path);path=runs.log_path(run)
    with path.open("ab") as stream:stream.write(b"unpublished tail\n")
    inode=path.stat().st_ino;original=os.read;seen=[]
    def watched(fd,size):
        if os.fstat(fd).st_ino==inode:seen.append(True)
        return original(fd,size)
    monkeypatch.setattr(os,"read",watched)
    with pytest.raises(CaptureUnavailable):runs.records(run)
    assert not seen


def test_append_refuses_an_unpublished_tail_without_repeating_the_frame(tmp_path):
    host,runs,run=transcript(tmp_path);path=runs.log_path(run)
    with path.open("ab") as stream:stream.write(b"unpublished tail\n")
    before=path.read_bytes();meta=runs.meta_path(run).read_bytes()
    with pytest.raises(CaptureUnavailable):runs.append(run,{"event":"answer","text":"new"})
    assert path.read_bytes()==before and runs.meta_path(run).read_bytes()==meta


def test_failed_metadata_seal_leaves_durable_unpublished_frame_and_no_duplicate(tmp_path,monkeypatch):
    host,runs,run=transcript(tmp_path);path=runs.log_path(run)
    before=path.read_bytes();meta=runs.meta_path(run).read_bytes();original=host.seal
    def failed(family,payload):
        if family=="native.meta":return {"sha256":"0"*64}
        return original(family,payload)
    monkeypatch.setattr(host,"seal",failed)
    with pytest.raises(CaptureUnavailable):runs.append(run,{"event":"answer","text":"durable new frame"})
    after=path.read_bytes();assert after.startswith(before) and after!=before
    assert runs.meta_path(run).read_bytes()==meta
    with pytest.raises(CaptureUnavailable):runs.records(run)
    with pytest.raises(CaptureUnavailable):runs.append(run,{"event":"answer","text":"durable new frame"})
    assert path.read_bytes()==after


def test_follow_rechecks_source_before_delivering_a_cached_frame(tmp_path,monkeypatch):
    host,runs,run=transcript(tmp_path);stream=runs.follow(run)
    assert next(stream)["seq"]==1;host.seals.clear()
    def forbidden(*args,**kwargs):pytest.fail("denied follow read an original")
    monkeypatch.setattr(runs,"read_native_file",forbidden)
    with pytest.raises(ValueError):next(stream)


def test_follow_remasks_each_verified_cached_frame_without_rewriting_bytes(tmp_path):
    host,runs,run=transcript(tmp_path);before=runs.log_path(run).read_bytes();stream=runs.follow(run)
    assert next(stream)["seq"]==1;host.mask="Later protected excerpt"
    assert next(stream)["record"]["text"]=="[masked]"
    stream.close();assert runs.log_path(run).read_bytes()==before


def test_independent_captured_stores_serialize_append_frontiers(tmp_path):
    from core.durable import RunStore
    host=ProjectedHost();one=RunStore(tmp_path/"runs",capture=host);run=one.create()
    two=RunStore(one.root,capture=host)
    def write(index):return (one if index%2 else two).append(run.run_id,{"event":"answer","text":str(index)})["seq"]
    with ThreadPoolExecutor(max_workers=4) as pool:seqs=list(pool.map(write,range(20)))
    assert sorted(seqs)==list(range(1,21))
    assert sorted(int(v["text"]) for v in one.records(run.run_id))==list(range(20))


def test_captured_create_cannot_reset_an_existing_transcript(tmp_path):
    host,runs,run=transcript(tmp_path);before=runs.meta_path(run).read_bytes()
    with pytest.raises(ValueError,match="already exists"):runs.create(run_id=run)
    assert runs.meta_path(run).read_bytes()==before and len(runs.records(run))==2


def test_legacy_store_cannot_read_through_an_active_capture_scope(tmp_path):
    from core.durable import RunStore
    from core.runtime.capture_scope import bind_capture
    legacy=RunStore(tmp_path/"legacy");run=legacy.create();legacy.append(run.run_id,{"event":"answer","text":"old"})
    with bind_capture(ProjectedHost(),tmp_path/"private"):
        with pytest.raises(CaptureUnavailable):legacy.records(run.run_id)


def test_closed_capture_scope_cannot_be_reused_for_original_reads(tmp_path):
    from core.durable import RunStore
    from core.runtime.capture_scope import bind_capture
    with bind_capture(ProjectedHost(),tmp_path/"private"):
        runs=RunStore(tmp_path/"ignored");run=runs.create();runs.append(run.run_id,{"event":"answer","text":"new"})
    with pytest.raises(CaptureUnavailable):runs.records(run.run_id)


class RecordingReadHost(ProjectedHost):
    available=True
    later_mask=""
    def read(self,family,payload):
        if not self.available:return {"unavailable":True}
        value=super().read(family,payload)
        if self.later_mask:value=json.loads(json.dumps(value).replace(self.later_mask,"[masked]"))
        return value


class RecordingReadBus:
    def list_tools(self):return ["fixture_tool"]
    def describe_tool(self,name):return {"name":name,"description":"Later protected catalogue"}
    def dispatch(self,*args,**kwargs):pytest.fail("recorded replay reached a live tool")


@pytest.fixture
def captured_recording(tmp_path):
    from types import SimpleNamespace
    from core.durable import RunStore
    from core.runtime.capture_scope import bind_capture
    from core.runtime.replay import Recorder
    host=RecordingReadHost()
    with bind_capture(host,tmp_path/"private"):
        store=RunStore(tmp_path/"ignored",capture=host)
        run=store.create()
        store.append(run.run_id,{"event":"mission_started","objective":"Synthetic objective"})
        recorder=Recorder(store,run.run_id)
        recorder.catalogue(RecordingReadBus(),["fixture_tool"])
        recorder.wrap(lambda _:"Later protected answer",kind="mission")([])
        recorder.wrap(lambda _:"Second protected answer",kind="mission")([])
        call=recorder.tool_requested("fixture_tool",{"args":[],"kwargs":{"q":"Later protected query"}})
        recorder.dispatch("fixture_tool",{"args":[],"kwargs":{"q":"Later protected query"}},
            SimpleNamespace(stdout="Later protected result",stderr="",exit_code=0,evidence=None),capture_id=call)
        yield host,store,run,recorder


def test_captured_recording_and_resumed_ordinals_never_open_local_io_copies(captured_recording,monkeypatch):
    from pathlib import Path
    from core.runtime.replay import Recorder,open_for_replay
    host,store,run,rec=captured_recording
    for path in (rec.model_path,rec.tools_path):path.write_text('{"forged":"local original"}\n')
    original=Path.open
    def guard(path,*args,**kwargs):
        if path in (rec.model_path,rec.tools_path):pytest.fail("captured replay read a local I/O copy")
        return original(path,*args,**kwargs)
    monkeypatch.setattr(Path,"open",guard)
    resumed=Recorder(store,run.run_id)
    assert (resumed._calls,resumed._dispatches)==(2,1)
    recording=open_for_replay(store,run.run_id)
    assert recording.model().serve("mission",[])=="Later protected answer"
    assert recording.bus(RecordingReadBus()).dispatch("fixture_tool",q="Later protected query").stdout=="Later protected result"
    assert len(recording.calls)==2 and len(recording.dispatches)==1


@pytest.mark.parametrize("edge",["model","tool","catalogue"])
def test_every_captured_replay_delivery_rechecks_current_source(captured_recording,edge):
    from core.runtime.replay import ReplayRefused,open_for_replay
    host,store,run,rec=captured_recording
    recording=open_for_replay(store,run.run_id);model=recording.model();bus=recording.bus(RecordingReadBus())
    host.available=False
    with pytest.raises(ReplayRefused):
        if edge=="model":model.serve("mission",[])
        elif edge=="tool":bus.dispatch("fixture_tool",q="Later protected query")
        else:bus.describe_tool("fixture_tool")
    assert model._served==0 and not bus._served
    host.available=True
    assert model.serve("mission",[])=="Later protected answer"
    assert bus.dispatch("fixture_tool",q="Later protected query").stdout=="Later protected result"


@pytest.mark.parametrize("edge",["model","tool","catalogue"])
def test_cached_captured_replay_uses_current_masks(captured_recording,edge):
    from core.runtime.replay import open_for_replay
    host,store,run,rec=captured_recording;recording=open_for_replay(store,run.run_id)
    host.later_mask={"model":"Later protected answer","tool":"Later protected result","catalogue":"Later protected catalogue"}[edge]
    if edge=="model":value=recording.model().serve("mission",[])
    elif edge=="tool":value=recording.bus(RecordingReadBus()).dispatch("fixture_tool",q="Later protected query").stdout
    else:value=recording.bus(RecordingReadBus()).describe_tool("fixture_tool")["description"]
    assert value=="[masked]"


def test_captured_tool_argument_mask_change_refuses_without_consuming_or_live_fallback(captured_recording):
    from core.runtime.replay import ReplayRefused,open_for_replay
    host,store,run,rec=captured_recording;bus=open_for_replay(store,run.run_id).bus(RecordingReadBus())
    host.later_mask="Later protected query"
    with pytest.raises(ReplayRefused):bus.dispatch("fixture_tool",q="Later protected query")
    assert not bus._served


@pytest.mark.parametrize("mutation",["run","call_bool","capture_id","extra","expired","duplicate"])
def test_captured_recording_refuses_bad_readback_framing_and_cursors(captured_recording,mutation,monkeypatch):
    from core.runtime.replay import Recorder
    host,store,run,rec=captured_recording;read=host.read
    def changed(family,payload):
        result=read(family,{**payload,"after":""} if mutation=="duplicate" else payload)
        value=result["value"]
        if mutation=="run" and value:value["run_id"]="run_20000101T000000-aabbccdd"
        if mutation=="call_bool" and value:value["call"]=True
        if mutation=="capture_id" and value:value["capture_id"]="not-an-id"
        if mutation=="extra":result["leaked"]="synthetic"
        if mutation=="expired":result["expires_at"]="2000-01-01T00:00:00+00:00"
        return result
    monkeypatch.setattr(host,"read",changed)
    with pytest.raises(CaptureUnavailable):Recorder(store,run.run_id)


def test_captured_record_admission_reserves_room_for_readback_envelope(recorder):
    from core.runtime.capture import MAX_RECORD_BYTES
    rec,host=recorder;before=len(host.events)
    with pytest.raises(CaptureUnavailable):
        rec._captured("tool.catalogue",{"capture_id":"a"*32,"call":0,"catalogue":[{"name":"x","description":"x"*MAX_RECORD_BYTES}]})
    assert len(host.events)==before



def test_captured_recording_stream_is_bounded_before_replay_or_ordinal_recovery(captured_recording,monkeypatch):
    from core.runtime import capture_scope
    from core.runtime.replay import Recorder
    host,store,run,rec=captured_recording
    monkeypatch.setattr(capture_scope,"MAX_FILE_BYTES",1)
    with pytest.raises(CaptureUnavailable):Recorder(store,run.run_id)


def test_captured_replay_reports_governance_refusal_at_admission(captured_recording,monkeypatch):
    from core.runtime.replay import ReplayRefused,open_for_replay
    host,store,run,rec=captured_recording
    monkeypatch.setattr(host,"authorize",lambda *a,**k:{"allowed":False})
    with pytest.raises(ReplayRefused,match="unavailable under current source policy"):
        open_for_replay(store,run.run_id)
