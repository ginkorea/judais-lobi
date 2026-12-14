"""Synthetic producer projection only; real host USPI integration is separate."""
from concurrent.futures import ThreadPoolExecutor
import json
import os

import pytest

from core.runtime.capture import CaptureUnavailable
from core.runtime import capture_scope as module
from core.runtime.capture_scope import CaptureScope, active_capture, bind_capture
from tests.test_host_capture import Host as RecordingHost


class Port(RecordingHost):
    def __init__(self):
        super().__init__()
        self.names={"Synthetic Sensitive"}
        self.closed=False
        self.calls=[]
    def close(self):
        self.closed=True
    def record(self,family,payload):
        if not family.startswith("embedding."):
            pytest.fail("native bookkeeping must project, not invent an agent observation")
        return super().record(family,payload)
    def project(self,family,payload):
        if self.closed:raise OSError("synthetic private diagnostic")
        self.calls.append(family)
        def walk(value):
            if isinstance(value,dict):
                return {key:walk(item) for key,item in value.items() if key not in {"password","api_key"}}
            if isinstance(value,list):return [walk(item) for item in value]
            if isinstance(value,str):
                for name in self.names:value=value.replace(name,"[masked]")
            return value
        return self._log_projection(family,walk(payload))


@pytest.fixture(autouse=True)
def scope_state():
    old_active,old_required=module._ACTIVE,module._REQUIRED
    module._ACTIVE,module._REQUIRED=None,False
    try:yield
    finally:module._ACTIVE,module._REQUIRED=old_active,old_required


@pytest.fixture
def scope(tmp_path):
    port=Port()
    with bind_capture(port,tmp_path/"private") as scope:
        yield scope,port


def test_scope_is_process_wide_but_cannot_overlap_or_fall_back_after_close(tmp_path):
    port=Port()
    assert active_capture() is None
    with bind_capture(port,tmp_path/"private") as scope:
        with ThreadPoolExecutor(max_workers=1) as workers:
            assert workers.submit(active_capture).result() is scope
        with pytest.raises(CaptureUnavailable):
            with bind_capture(port,tmp_path/"second"):pass
    with pytest.raises(CaptureUnavailable):active_capture()
    with bind_capture(Port(),tmp_path/"third") as other:
        assert active_capture() is other


@pytest.mark.parametrize("bad",["symlink","public","file"])
def test_unsafe_existing_root_is_refused_without_changing_it(tmp_path,bad):
    root=tmp_path/"root"
    if bad=="symlink":
        target=tmp_path/"target";target.mkdir(mode=0o700);root.symlink_to(target,target_is_directory=True)
    elif bad=="public":root.mkdir(mode=0o755);root.chmod(0o755)
    else:root.write_text("synthetic original")
    with pytest.raises(CaptureUnavailable):CaptureScope(Port(),root)
    if bad=="public":assert root.stat().st_mode&0o777==0o755
    if bad=="file":assert root.read_text()=="synthetic original"


def test_native_file_names_are_opaque_and_json_files_are_private(scope):
    captured,port=scope
    path=captured.file("audit","Synthetic Sensitive", ".jsonl")
    assert "Synthetic Sensitive" not in str(path)
    captured.append(path,{"public":1})
    assert captured.read(path)==b'{"public":1}\n'
    assert path.stat().st_mode&0o777==0o600
    assert path.parent.stat().st_mode&0o777==0o700
    assert captured.root.stat().st_mode&0o777==0o700


@pytest.mark.parametrize("kind",["symlink","hardlink","public"])
def test_native_file_io_rejects_unsafe_leaves(scope,tmp_path,kind):
    captured,_=scope;path=captured.file("audit","synthetic", ".jsonl")
    original=tmp_path/"outside";original.write_bytes(b"synthetic original");original.chmod(0o600)
    if kind=="symlink":path.symlink_to(original)
    elif kind=="hardlink":os.link(original,path)
    else:path.write_bytes(b"synthetic original");path.chmod(0o644)
    with pytest.raises(CaptureUnavailable):captured.append(path,{"public":1})
    with pytest.raises(CaptureUnavailable):captured.read(path)
    assert original.read_bytes()==b"synthetic original"


def test_failed_atomic_replace_keeps_original_and_removes_temporary(scope,monkeypatch):
    captured,_=scope;path=captured.file("approvals","synthetic", ".json")
    captured.atomic(path,{"public":1})
    def fail(*args):raise OSError("synthetic private diagnostic")
    monkeypatch.setattr(module.os,"replace",fail)
    with pytest.raises(CaptureUnavailable) as error:captured.atomic(path,{"public":2})
    assert "synthetic private diagnostic" not in str(error.value)
    assert captured.read(path)==b'{"public":1}'
    assert not list(path.parent.glob(".capture-*"))


def test_file_capacity_refuses_before_appending(scope,monkeypatch):
    captured,_=scope;path=captured.file("audit","synthetic", ".jsonl")
    captured.append(path,{"public":1});before=path.read_bytes()
    monkeypatch.setattr(module,"MAX_FILE_BYTES",len(before)+1)
    with pytest.raises(CaptureUnavailable):captured.append(path,{"public":2})
    assert path.read_bytes()==before


def test_scope_projects_before_stringification_and_preserves_operational_identity(scope):
    captured,_=scope
    class Opaque:
        def __str__(self):pytest.fail("opaque value stringified")
    with pytest.raises(CaptureUnavailable):captured.project("native.audit",{"data":Opaque()})
    with pytest.raises(CaptureUnavailable):captured.project("native.approval",
        {"arguments":{"query":"Synthetic Sensitive"}},preserve=("arguments",))


def test_original_audit_projects_all_text_and_nested_argument_keys_before_file(scope,tmp_path):
    from core.policy.audit import AuditLogger
    from core.contracts.schemas import AuditEntry
    captured,port=scope;old=tmp_path/"old-audit.jsonl";old.write_text("synthetic unrelated legacy")
    audit=AuditLogger(old)
    audit.log(AuditEntry(event_type="tool_dispatch",tool_name="synthetic_tool",action="read",
        scopes=["read"],verdict="allowed",detail=json.dumps({"reason":"Synthetic Sensitive",
            "arguments":json.dumps({"query":"Synthetic Sensitive","api_key":"unshaped"})})))
    assert audit.path.is_relative_to(captured.root)
    assert old.read_text()=="synthetic unrelated legacy"
    raw=audit.path.read_text()
    assert "Synthetic Sensitive" not in raw and "unshaped" not in raw
    detail=json.loads(audit.tail(1)[0]["detail"])
    assert isinstance(detail["arguments"],str)
    assert json.loads(detail["arguments"])=={"query":"[masked]"}
    assert set(port.calls)=={"native.protocol","native.audit","native.log","native.log.read"}


def test_audit_current_read_projects_again_without_rewriting_original(scope,tmp_path):
    from core.policy.audit import AuditLogger
    from core.contracts.schemas import AuditEntry
    _,port=scope;audit=AuditLogger(tmp_path/"logical")
    audit.log(AuditEntry(event_type="synthetic",tool_name="synthetic_tool",action="read",
        scopes=[],verdict="allowed",detail="later protected text"))
    before=audit.path.read_bytes();port.names.add("later protected text")
    assert audit.tail(1)[0]["detail"]=="[masked]"
    assert audit.path.read_bytes()==before


def test_closed_host_never_falls_back_to_original_audit_path(scope,tmp_path):
    from core.policy.audit import AuditLogger
    from core.contracts.schemas import AuditEntry
    _,port=scope;old=tmp_path/"old-audit.jsonl";audit=AuditLogger(old);port.closed=True
    with pytest.raises(CaptureUnavailable):audit.log(AuditEntry(event_type="synthetic",
        tool_name="synthetic_tool",action="read",scopes=[],verdict="allowed",detail="Synthetic Sensitive"))
    assert not old.exists() and not audit.path.exists()


def test_approval_free_text_projects_but_exact_safe_arguments_are_preserved(scope,tmp_path):
    from core.runtime.approvals import ApprovalStore,APPROVED
    captured,port=scope;old=tmp_path/"old-approvals";store=ApprovalStore(old)
    named=store.request(tool="synthetic_tool",arguments={"query":"synthetic public"},
        objective="Synthetic Sensitive objective",reason="Synthetic Sensitive reason")
    result=store.decide(named,approve=True,decided_by="Synthetic Sensitive",note="Synthetic Sensitive note")
    assert result.state==APPROVED and store.get(named).arguments=={"query":"synthetic public"}
    assert store.root.is_relative_to(captured.root) and not old.exists()
    assert "Synthetic Sensitive" not in ''.join(p.read_text() for p in store.root.glob("*.json"))
    assert store.get(named).decided_by=="[masked]"
    assert set(port.calls)=={"native.protocol","native.approval"}


def test_changed_approval_arguments_refuse_before_any_file_or_decision(scope,tmp_path):
    from core.runtime.approvals import ApprovalStore
    _,port=scope;store=ApprovalStore(tmp_path/"old")
    with pytest.raises(CaptureUnavailable):store.request(tool="synthetic_tool",
        arguments={"query":"Synthetic Sensitive"})
    assert not list(store.root.glob("*.json"))
    named=store.request(tool="synthetic_tool",arguments={"query":"later protected text"})
    before=store._path(named).read_bytes();port.names.add("later protected text")
    with pytest.raises(CaptureUnavailable):store.decide(named,approve=True,decided_by="synthetic person")
    assert store._path(named).read_bytes()==before


@pytest.mark.parametrize("field",["tool","arguments","objective","reason","run_id"])
def test_approval_input_refuses_opaque_values_before_stringification(scope,tmp_path,field):
    from core.runtime.approvals import ApprovalStore
    class Opaque:
        def __str__(self):pytest.fail("opaque approval input stringified")
    values={"tool":"synthetic_tool","arguments":{},"objective":"", "reason":"", "run_id":""}
    values[field]=Opaque();store=ApprovalStore(tmp_path/"old")
    with pytest.raises(CaptureUnavailable):store.request(**values)
    assert not list(store.root.glob("*.json"))


def test_default_run_store_is_bound_to_same_host_scope_without_reading_old_root(scope,tmp_path):
    from core.durable import RunStore
    captured,port=scope;old=tmp_path/"old-runs"
    store=RunStore(old);_run=store.create(meta={"objective":"Synthetic Sensitive"})
    assert store.capture is port and store.root==captured.directory("runs")
    assert not old.exists()
    assert "Synthetic Sensitive" not in ''.join(p.read_text() for p in store.root.rglob("*.json"))


def test_memory_bank_projects_before_digest_embedding_and_storage(scope,tmp_path):
    from core.memory.bank import MemoryBank
    from types import SimpleNamespace as NS
    captured,port=scope;seen=[]
    class Embeddings:
        def create(self,**args):
            seen.append(args["input"])
            return NS(data=[NS(embedding=[1.,0.])])
    old=tmp_path/"old-bank"
    bank=MemoryBank(old,principal="Synthetic Sensitive",skill="Synthetic Sensitive skill",
        embedding_client=NS(embeddings=Embeddings()))
    note=bank.add_note("Synthetic Sensitive title","Synthetic Sensitive body",
        sources=["Synthetic Sensitive source"],run_id="synthetic-run")
    assert note is not None and note.body=="[masked] body"
    assert seen and all("Synthetic Sensitive" not in item for item in seen)
    assert not old.exists() and bank.db_path.is_relative_to(captured.root)
    assert bank.db_path.stat().st_mode&0o777==0o600
    assert "Synthetic Sensitive" not in bank.principal+bank.skill
    assert b"Synthetic Sensitive" not in bank.db_path.read_bytes()
    with bank._connect() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0]=="delete"
        assert connection.execute("PRAGMA page_count").fetchone()[0]<=connection.execute("PRAGMA max_page_count").fetchone()[0]
    assert set(port.calls)=={"native.protocol","native.memory.note","native.memory","embedding.input"}


def test_memory_current_reads_mask_without_rewriting_and_do_not_use_stale_vectors(scope,tmp_path):
    from core.memory.bank import MemoryBank
    _,port=scope;bank=MemoryBank(tmp_path/"logical")
    note=bank.add_note("public title","later protected body",sources=["public source"])
    assert note is not None
    assert bank.write("add",label="public-label",body="later protected body",
        reason="public reason",source="operator")[0]==0
    with bank._connect() as connection:
        connection.execute("UPDATE notes SET embedding=?",(b"synthetic-old-vector",))
        bank._seal_memory_row("note",connection,note.id)
    before=bank.db_path.read_bytes();port.names.add("later protected body")
    assert bank.notes()[0].body=="[masked]"
    assert bank.blocks()[0].body=="[masked]"
    assert bank._note_rows()[0][8] is None
    assert "later protected body" not in bank._read_handle(note.handle)[1]
    assert bank.db_path.read_bytes()==before


def test_memory_label_redaction_refuses_rather_than_retargeting_replace_or_delete(scope,tmp_path):
    from core.memory.bank import MemoryBank
    _,port=scope;bank=MemoryBank(tmp_path/"logical")
    with pytest.raises(CaptureUnavailable):bank.write("add",label="Synthetic Sensitive",
        body="public body",reason="public reason",source="operator")
    assert not bank.blocks()
    assert bank.write("add",label="later protected label",body="public body",
        reason="public reason",source="operator")[0]==0
    before=bank.db_path.read_bytes();port.names.add("later protected label")
    with pytest.raises(CaptureUnavailable):bank.write("delete",label="later protected label",reason="public reason")
    assert bank.db_path.read_bytes()==before


@pytest.mark.parametrize("field",["title","body","sources","importance","as_of"])
def test_memory_inputs_refuse_opaque_values_before_stringification_or_embedding(scope,tmp_path,field):
    from core.memory.bank import MemoryBank
    class Opaque:
        def __str__(self):pytest.fail("opaque memory input stringified")
    bank=MemoryBank(tmp_path/"logical")
    values={"title":"public title","body":"public body","sources":[],"importance":3,"as_of":""}
    values[field]=Opaque()
    with pytest.raises(CaptureUnavailable):bank.add_note(**values)
    assert not bank.notes()


def test_outer_cli_binds_before_agent_build_and_keeps_one_port_until_reaped(tmp_path,monkeypatch):
    from types import SimpleNamespace as NS
    from core import cli
    from core.runtime import capture
    from core.memory.bank import MemoryBank
    from core.policy.audit import AuditLogger
    port=Port();seen=[]
    monkeypatch.setattr(capture,"SocketCapture",lambda descriptor:port)
    def build(cls,args):
        assert active_capture().port is port and args._session_capture is port
        seen.append("build")
        _audit=AuditLogger(tmp_path/"unrelated-audit")
        bank=MemoryBank(tmp_path/"unrelated-bank")
        bank.add_note("public title","Synthetic Sensitive body")
        return NS(text_color="cyan"),"synthetic-agent"
    def mission(elf,args,name,style):
        assert active_capture().port is args._session_capture is port
        assert not port.closed
        seen.append("mission")
        return "synthetic-result"
    monkeypatch.setattr(cli,"_build_agent",build);monkeypatch.setattr(cli,"_mission",mission)
    args=NS(capture="fd:synthetic",capture_root=str(tmp_path/"private"))
    assert cli._captured_mission(object,args)=="synthetic-result"
    assert seen==["build","mission"] and port.closed and not hasattr(args,"_session_capture")
    assert not (tmp_path/"unrelated-audit").exists() and not (tmp_path/"unrelated-bank").exists()
    with pytest.raises(CaptureUnavailable):active_capture()


@pytest.mark.parametrize("failure",["root","build","mission"])
def test_outer_cli_startup_failure_closes_channel_and_never_discloses_content(tmp_path,monkeypatch,failure):
    from types import SimpleNamespace as NS
    from core import cli
    from core.runtime import capture
    port=Port();seen=[];root=tmp_path/"private"
    if failure=="root":root.mkdir(mode=0o755);root.chmod(0o755)
    monkeypatch.setattr(capture,"SocketCapture",lambda descriptor:port)
    def build(cls,args):
        seen.append("build")
        if failure=="build":raise RuntimeError("synthetic-private-startup-content")
        return NS(),"synthetic-agent"
    def mission(*args):raise SystemExit("synthetic-private-startup-content")
    monkeypatch.setattr(cli,"_build_agent",build);monkeypatch.setattr(cli,"_mission",mission)
    args=NS(capture="fd:synthetic",capture_root=str(root))
    with pytest.raises(SystemExit) as error:cli._captured_mission(object,args)
    assert "synthetic-private-startup-content" not in str(error.value)
    assert port.closed and not hasattr(args,"_session_capture")
    if failure=="root":assert not seen and root.stat().st_mode&0o777==0o755


def test_real_agent_bootstrap_reads_no_legacy_chat_database_or_dotenv(scope,tmp_path,monkeypatch):
    from types import SimpleNamespace as NS
    from core import agent as module
    from core.contracts.schemas import PersonalityConfig
    profile=tmp_path/"profile";profile.mkdir();(profile/".elf_env").write_text("SYNTHETIC_KEY=not-a-real-credential")
    def forbidden(*args,**kwargs):pytest.fail("captured mission read unrelated legacy chat/config state")
    monkeypatch.setattr(module,"UnifiedMemory",forbidden)
    monkeypatch.setattr(module,"load_dotenv",forbidden)
    config=PersonalityConfig(name="synthetic-agent",system_message="synthetic system prompt",examples=[],
        env_path=str(profile),text_color="cyan",rag_enhancement_style="synthetic")
    agent=module.Agent(config=config,provider="local",model="synthetic-model",
        client=NS(default_model="synthetic-model"),tools=NS(),debug=False)
    from core.runtime.capture_scope import MissionBootstrapMemory
    assert isinstance(agent.memory,MissionBootstrapMemory)
    assert agent.memory.load_short()==[]
    assert agent.history==[{"role":"system","content":"synthetic system prompt"}]
    with pytest.raises(CaptureUnavailable):agent.memory.add_short("user","not silently discarded")


@pytest.mark.parametrize("flags",[
    ["--mission","--capture","fd:synthetic"],
    ["--mission","--capture-root","synthetic-root"],
    ["--mission","--capture","fd:synthetic","--capture-root","synthetic-root","--approve","ap_synthetic"],
])
def test_cli_rejects_incomplete_or_unverified_capture_setup_before_agent_build(flags,monkeypatch):
    import sys
    from core import cli
    def forbidden(*args):pytest.fail("invalid capture setup built an agent")
    monkeypatch.setattr(cli,"_build_agent",forbidden)
    monkeypatch.setattr(sys,"argv",["tai","synthetic prompt",*flags])
    with pytest.raises(SystemExit) as error:cli._main(object)
    assert error.value.code==2


@pytest.mark.parametrize('response',[{}, {'schema':'old-protocol'},
    {'schema':'judais.capture.task-sources/1'}, {'schema':'judais.capture.sources/2'}, {'schema':'judais.capture.sources/3'}, {'schema':'judais.capture.sources/4'}, {'schema':'judais.capture.sources/5'},
    {'schema':'judais.capture.sources/2','extra':True}])
def test_missing_or_different_source_protocol_never_opens_a_native_store(tmp_path,response):
    class Unmatched(Port):
        def project(self,family,payload):
            assert family=='native.protocol'
            return response
    root=tmp_path/'unopened'
    with pytest.raises(CaptureUnavailable):CaptureScope(Unmatched(),root)
    assert not root.exists()
