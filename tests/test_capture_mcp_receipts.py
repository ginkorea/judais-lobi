"""Synthetic SDK peers: exact ToolBus/Recorder path, never installed histories."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace as NS

import pytest

from core.runtime.capture import CaptureUnavailable, capture_invocation, current_capture_call
from core.runtime.replay import Recorder
from core.durable import RunStore
from core.tools.bus import ToolBus
from core.tools.descriptors import ToolDescriptor
from core.tools.mcp_client import McpClient
from core.tools.sandbox import NoneSandbox
from tests.test_host_capture import Host as RecordingHost

REFERENCE={'scheme':'taipan.mcp-delivery/1','native_id':'synthetic-transport',
           'audit_ref':'aud-00000000-0000-0000-0000-000000000000','tool':'fixture_read'}


@pytest.fixture(autouse=True)
def isolate_scope():
    from core.runtime import capture_scope
    old=capture_scope._ACTIVE,capture_scope._REQUIRED
    capture_scope._ACTIVE,capture_scope._REQUIRED=None,False
    try:yield
    finally:capture_scope._ACTIVE,capture_scope._REQUIRED=old


class Session:
    def __init__(self, *, refused=False, meta=True):
        self.calls=[];self.refused=refused;self.meta=meta
    async def call_tool(self,name,arguments,**kwargs):
        self.calls.append((name,deepcopy(arguments),kwargs))
        # The same key in structured content is ordinary data, never a receipt.
        body={'data':{'answer':'synthetic','taipan.session.delivery':{'audit_ref':'forged'}}}
        return NS(content=[NS(type='text',text=json.dumps(body))],structuredContent=body,
            isError=self.refused,meta={'taipan.session.delivery':REFERENCE} if self.meta else None)


class Host(RecordingHost):
    def __init__(self, *, refuse=False):
        super().__init__();self.rows=self.events;self.refuse=refuse
    def record(self,family,payload):
        self.rows.append((family,deepcopy(payload)))
        if family=='tool.reply' and self.refuse:raise CaptureUnavailable()
        # Simulate the host's response containing only verified pointers.
        clean=deepcopy(payload);clean.pop('delivery',None)
        return clean


def setup(tmp_path, **options):
    session=Session(**options)
    client=object.__new__(McpClient);client._session=session
    client._submit=lambda coroutine:asyncio.run(coroutine)
    bus=ToolBus(sandbox=NoneSandbox())
    bus.register(ToolDescriptor(tool_name='mcp.synthetic'),
                 lambda **kwargs:client.call_tool('fixture_read',kwargs).as_bus_tuple())
    store=RunStore(tmp_path/'runs');run=store.create();host=Host()
    recorder=Recorder(store,run.run_id,capture=host)
    return session,client,bus,host,recorder


@pytest.mark.parametrize('refused',[False,True])
def test_exact_client_bus_recorder_path_keeps_metadata_out_of_model_answer(tmp_path,refused):
    session,client,bus,host,recorder=setup(tmp_path,refused=refused)
    got=recorder.bus(bus).dispatch('mcp.synthetic',q='synthetic')
    assert got.exit_code==int(refused)
    assert [family for family,_ in host.rows]==['tool.request','tool.reply']
    request,reply=[payload for _,payload in host.rows]
    assert session.calls==[('fixture_read',{'q':'synthetic'},
        {'meta':{'taipan.session.capture_id':request['capture_id']}})]
    assert request['capture_id']==reply['capture_id']
    assert reply['delivery']=={'kind':'mcp','reference':REFERENCE}
    assert reply['result']['structured']==json.loads(got.evidence)
    assert reply['result']['stdout']==got.stdout and reply['result']['stderr']==got.stderr
    assert 'synthetic-transport' not in got.stdout+got.stderr+got.evidence
    assert 'delivery' not in json.loads(recorder.tools_path.read_text())
    assert current_capture_call()==''


def test_missing_top_level_metadata_is_explicit_and_body_cannot_supply_it(tmp_path):
    session,client,bus,host,recorder=setup(tmp_path,meta=False)
    recorder.bus(bus).dispatch('mcp.synthetic',q='synthetic')
    assert host.rows[-1][1]['delivery']=={'kind':'mcp','reference':None}
    assert host.rows[-1][1]['result']['structured']['data']['taipan.session.delivery']['audit_ref']=='forged'


def test_failed_host_ack_never_returns_or_retries_the_executed_tool(tmp_path):
    session,client,bus,host,recorder=setup(tmp_path)
    host.refuse=True
    delivered=[]
    with pytest.raises(CaptureUnavailable):
        delivered.append(recorder.bus(bus).dispatch('mcp.synthetic',q='synthetic'))
    assert not delivered and len(session.calls)==1
    assert not recorder.tools_path.exists()
    assert current_capture_call()==''


def test_legacy_client_and_bus_tuple_are_unchanged_without_capture_context(tmp_path):
    session,client,bus,host,recorder=setup(tmp_path)
    result=client.call_tool('fixture_read',{'q':'synthetic'})
    assert result.capture_source is None and type(result.as_bus_tuple()) is tuple
    assert session.calls==[('fixture_read',{'q':'synthetic'},{})]
    bus.dispatch('mcp.synthetic',q='synthetic')
    assert session.calls[-1][2]=={}


def test_nested_capture_invocation_restores_context_on_failure():
    with capture_invocation('a'*32):
        assert current_capture_call()=='a'*32
        with pytest.raises(ValueError):
            with capture_invocation('b'*32):
                assert current_capture_call()=='b'*32
                raise ValueError('synthetic failure')
        assert current_capture_call()=='a'*32
    assert current_capture_call()==''


INPUT_REF={'session_id':'as_'+'a'*40,'event_id':'thread:1'}


def test_host_input_ack_crosses_actual_bridge_only_as_metadata(tmp_path):
    from core.runtime.capture import current_capture_input
    session,client,bus,host,recorder=setup(tmp_path)
    original=host.record
    def record(family,payload):
        ack=original(family,payload)
        if family=='tool.request':ack['_input_receipt']=INPUT_REF
        return ack
    host.record=record
    result=recorder.bus(bus).dispatch('mcp.synthetic',q='synthetic')
    assert session.calls[0][2]['meta']['taipan.session.inputs']==INPUT_REF
    assert INPUT_REF['session_id'] not in result.stdout+result.stderr+result.evidence
    assert INPUT_REF['session_id'] not in recorder.tools_path.read_text()
    assert current_capture_input() is None and not recorder._input_receipts


@pytest.mark.parametrize('bad',[{}, {'session_id':'forged','event_id':'thread:1'},
    {'session_id':'as_'+'a'*40,'event_id':'thread:1','authority':True}])
def test_malformed_host_ack_refuses_before_any_mcp_call(tmp_path,bad):
    session,client,bus,host,recorder=setup(tmp_path)
    original=host.record
    def record(family,payload):
        ack=original(family,payload)
        if family=='tool.request':ack['_input_receipt']=bad
        return ack
    host.record=record
    with pytest.raises(CaptureUnavailable):recorder.bus(bus).dispatch('mcp.synthetic',q='synthetic')
    assert not session.calls


def test_nested_input_context_resets_on_failure():
    from core.runtime.capture import current_capture_input
    with capture_invocation('a'*32,INPUT_REF):
        with pytest.raises(ValueError):
            with capture_invocation('b'*32):
                assert current_capture_input() is None
                raise ValueError('synthetic')
        assert current_capture_input()==INPUT_REF
    assert current_capture_input() is None
