"""Synthetic originals and current private-channel head grants only."""
import hashlib
import json
import os

import pytest

from core.runtime import capture_scope as module
from core.runtime.capture import CaptureUnavailable
from core.runtime.capture_scope import bind_capture
from core.runtime.captured_log import CapturedLog,canonical
from tests.test_host_capture import ProjectedHost


@pytest.fixture(autouse=True)
def capture_state():
    old=module._ACTIVE,module._REQUIRED
    module._ACTIVE,module._REQUIRED=None,False
    try:yield
    finally:module._ACTIVE,module._REQUIRED=old


@pytest.fixture
def captured(tmp_path):
    host=ProjectedHost()
    with bind_capture(host,tmp_path/"private") as scope:
        path=scope.file("audit","synthetic-log",".jsonl")
        log=CapturedLog(scope,path,"audit")
        log.append({"event_type":"synthetic","tool_name":"fixture_tool","detail":"Synthetic Sensitive first"})
        log.append({"event_type":"synthetic","tool_name":"fixture_tool","detail":"Later protected second"})
        yield scope,host,log


def test_current_head_and_masks_are_required_and_the_original_is_unchanged(captured):
    scope,host,log=captured;raw=log.path.read_bytes()
    host.mask="Later protected second"
    assert log.records(tail=1)[0]["detail"]=="[masked]"
    assert log.path.read_bytes()==raw and b"Synthetic Sensitive" not in raw
    assert log.path.stat().st_mode&0o777==0o600


@pytest.mark.parametrize("mutation",["replace","reorder","duplicate","remove","tail","cross_stream"])
def test_log_tampering_never_returns_a_partial_record(captured,mutation):
    scope,host,log=captured;lines=log.path.read_bytes().splitlines(keepends=True)
    if mutation=="replace":lines[0]=lines[0].replace(b"first",b"other")
    elif mutation=="reorder":lines.reverse()
    elif mutation=="duplicate":lines.append(lines[0])
    elif mutation=="remove":lines.pop()
    elif mutation=="tail":lines[-1]=lines[-1][:-2]
    else:
        frame=json.loads(lines[0]);frame["stream_id"]="f"*64;lines[0]=canonical(frame)+b"\n"
    log.path.write_bytes(b"".join(lines))
    with pytest.raises(CaptureUnavailable):log.records()


def test_denied_source_is_checked_before_original_open(captured,monkeypatch):
    scope,host,log=captured
    host.authorize=lambda *a,**k:{"allowed":False}
    original=os.open
    def deny(path,*args,**kwargs):
        if str(path)==log.path.name:pytest.fail("denied original was opened")
        return original(path,*args,**kwargs)
    monkeypatch.setattr(os,"open",deny)
    with pytest.raises(CaptureUnavailable):log.records()


def test_same_size_replacement_is_detected_before_projecting_any_rows(captured,monkeypatch):
    scope,host,log=captured;projected=[];old=host.project
    def watch(family,payload):
        if family=="native.log.read":projected.append(payload)
        return old(family,payload)
    monkeypatch.setattr(host,"project",watch)
    log.path.write_bytes(log.path.read_bytes().replace(b"first",b"other"))
    with pytest.raises(CaptureUnavailable):log.records()
    assert not projected


def test_each_cached_frame_requires_fresh_source_clearance(captured,monkeypatch):
    scope,host,log=captured;old=host.project
    def change(family,payload):
        value=old(family,payload)
        if family=="native.log.read":host.authorize=lambda *a,**k:{"allowed":False}
        return value
    monkeypatch.setattr(host,"project",change)
    with pytest.raises(CaptureUnavailable):log.records()


def test_missing_source_witness_does_not_import_a_legacy_original(captured):
    scope,host,log=captured;host.log_heads.clear()
    with pytest.raises(CaptureUnavailable):log.records()
    before=log.path.read_bytes()
    with pytest.raises(CaptureUnavailable):log.append({"detail":"new"})
    assert log.path.read_bytes()==before


def test_old_audit_and_memory_objects_cannot_cross_into_required_capture(tmp_path):
    from core.policy.audit import AuditLogger
    from core.memory.bank import MemoryBank
    from core.contracts.schemas import AuditEntry
    audit=AuditLogger(tmp_path/"legacy.jsonl");bank=MemoryBank(tmp_path/"legacy-bank")
    bank.add_note("legacy title","legacy body")
    with bind_capture(ProjectedHost(),tmp_path/"private"):
        with pytest.raises(CaptureUnavailable):audit.tail()
        with pytest.raises(CaptureUnavailable):audit.log(AuditEntry(event_type="synthetic",tool_name="fixture",action="read",scopes=[],verdict="allowed"))
        with pytest.raises(CaptureUnavailable):bank.notes()
        with pytest.raises(CaptureUnavailable):bank.add_note("new title","new body")
    assert not audit.path.exists()


def test_cognition_helpers_cannot_read_an_unbound_path_inside_capture(tmp_path):
    from core.runtime.cognition import read_reasoning,read_graph
    path=tmp_path/"outside.jsonl";path.write_text('{"reasoning_schema":1}\n')
    with bind_capture(ProjectedHost(),tmp_path/"private"):
        for read in (read_reasoning,read_graph):
            with pytest.raises(CaptureUnavailable):read(path)


def test_closed_captured_log_cannot_reuse_a_live_fake_peer(tmp_path):
    host=ProjectedHost()
    with bind_capture(host,tmp_path/"private") as scope:
        log=CapturedLog(scope,scope.file("audit","synthetic-log",".jsonl"),"audit")
        log.append({"detail":"public"})
    with pytest.raises(CaptureUnavailable):log.records()
    with pytest.raises(CaptureUnavailable):log.append({"detail":"later"})


def test_published_head_is_the_exact_canonical_frame_digest(captured):
    scope,host,log=captured;lines=log.path.read_bytes().splitlines()
    head=host.log_heads[(log.kind,log.stream_id)]
    assert head=={"seq":2,"sha256":hashlib.sha256(lines[-1]).hexdigest(),"bytes":log.path.stat().st_size}



def test_known_masked_plain_audit_detail_is_not_reparsed_as_json(tmp_path):
    from core.policy.audit import AuditLogger
    from core.contracts.schemas import AuditEntry
    with bind_capture(ProjectedHost(),tmp_path/"private"):
        audit=AuditLogger(tmp_path/"logical")
        audit.log(AuditEntry(event_type="synthetic",tool_name="fixture",action="read",scopes=[],
            verdict="allowed",detail="Synthetic Sensitive"))
        row=audit.tail(1)[0]
        assert row["detail"]=="[masked]"
        assert "detail_encoding" not in row and "arguments_json" not in row


def test_quota_refusal_does_not_publish_a_new_log_head(captured,monkeypatch):
    scope,host,log=captured;head=dict(host.log_heads[(log.kind,log.stream_id)]);raw=log.path.read_bytes()
    monkeypatch.setattr(module,"MAX_NATIVE_BYTES",scope.budget.usage()[0]+1)
    with pytest.raises(CaptureUnavailable):log.append({"detail":"larger next frame"})
    assert host.log_heads[(log.kind,log.stream_id)]==head and log.path.read_bytes()==raw



def test_unbound_memory_refuses_before_a_configured_embedding_request(tmp_path):
    from types import SimpleNamespace
    from core.memory.bank import MemoryBank
    seen=[]
    class Embeddings:
        def create(self,**kwargs):seen.append(kwargs);return SimpleNamespace(data=[])
    bank=MemoryBank(tmp_path/"legacy-bank",embedding_client=SimpleNamespace(embeddings=Embeddings()))
    with bind_capture(ProjectedHost(),tmp_path/"private"):
        with pytest.raises(CaptureUnavailable):bank.add_note("private title","private body")
    assert not seen
