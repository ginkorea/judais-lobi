"""Actual native stores, synthetic data and a shared private quota."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3

import pytest

from core.runtime import capture_scope as module
from core.runtime.capture import CaptureUnavailable
from core.runtime.capture_scope import bind_capture, CaptureScope
from core.runtime.capture_budget import CaptureBudget
from tests.test_capture_scope import Port, scope_state


@pytest.fixture
def scope(tmp_path):
    with bind_capture(Port(),tmp_path/'private') as current:
        yield current


def test_individually_small_files_share_one_cumulative_limit(scope,monkeypatch):
    first=scope.file('audit','one','.jsonl');second=scope.file('history','two','.json')
    scope.append(first,{'value':'a'*20})
    used=scope.budget.usage()[0]
    monkeypatch.setattr(module,'MAX_NATIVE_BYTES',used+10)
    with pytest.raises(CaptureUnavailable):scope.atomic(second,{'value':'b'*20})
    assert not second.exists()
    assert scope.budget.usage()[0]==used


def test_real_run_model_audit_and_checkpoint_files_cannot_bypass_budget(scope,monkeypatch):
    from core.durable import RunStore,fsync_append,atomic_write_json
    store=RunStore(scope.root/'runs');run=store.create()
    fsync_append(store.model_path(run.run_id) if hasattr(store,'model_path') else store.directory(run.run_id)/'model.jsonl','{"synthetic":true}')
    used=scope.budget.usage()[0]
    monkeypatch.setattr(module,'MAX_NATIVE_BYTES',used+1)
    original=store.log_path(run.run_id).read_bytes()
    with pytest.raises(CaptureUnavailable):store.append(run.run_id,{'event':'synthetic','value':'x'*40})
    with pytest.raises(CaptureUnavailable):atomic_write_json(store.directory(run.run_id)/'checkpoint.json',{'synthetic':'x'*40})
    assert store.log_path(run.run_id).read_bytes()==original
    assert not [p for p in scope.root.rglob('.capture-*') if p.name!='.capture-budget.lock']


def test_atomic_staging_space_is_counted_and_failure_keeps_original(scope,monkeypatch):
    path=scope.file('approvals','one','.json');scope.atomic(path,{'value':'old'})
    before=path.read_bytes();used=scope.budget.usage()[0]
    monkeypatch.setattr(module,'MAX_NATIVE_BYTES',used+1)
    with pytest.raises(CaptureUnavailable):scope.atomic(path,{'value':'new'})
    assert path.read_bytes()==before and scope.budget.usage()[0]==used


def test_concurrent_writers_cannot_each_spend_the_same_remaining_bytes(scope,monkeypatch):
    paths=[scope.file('audit',str(i),'.jsonl') for i in range(2)]
    wire=json.dumps({'value':'x'*20},separators=(',',':')).encode()+b'\n'
    monkeypatch.setattr(module,'MAX_NATIVE_BYTES',len(wire)+1)
    def put(path):
        try:scope.append(path,{'value':'x'*20});return True
        except CaptureUnavailable:return False
    with ThreadPoolExecutor(max_workers=2) as pool:result=list(pool.map(put,paths))
    assert sum(result)==1 and scope.budget.usage()[0]==len(wire)


@pytest.mark.parametrize('kind',['symlink','hardlink','public','fifo'])
def test_unrelated_unsafe_entry_refuses_without_reading_or_changing_it(scope,tmp_path,kind):
    outside=tmp_path/'outside';outside.write_bytes(b'synthetic');outside.chmod(0o600)
    target=scope.root/'unsafe'
    if kind=='symlink':target.symlink_to(outside)
    elif kind=='hardlink':os.link(outside,target)
    elif kind=='public':target.write_bytes(b'synthetic');target.chmod(0o644)
    else:os.mkfifo(target,0o600)
    with pytest.raises(CaptureUnavailable):scope.atomic(scope.root/'safe.json',{'value':'new'})
    assert outside.read_bytes()==b'synthetic' and not (scope.root/'safe.json').exists()


def test_directory_count_is_bounded_before_creation(scope,monkeypatch):
    import core.runtime.capture_budget as budget_module
    count=scope.budget.usage()[1]
    monkeypatch.setattr(budget_module,'MAX_ENTRIES',count)
    with pytest.raises(CaptureUnavailable):scope.directory('another')
    assert not (scope.root/'another').exists()


def test_sqlite_reserves_rollback_space_and_releases_budget_on_context_exit(scope):
    path=scope.sqlite_file('memory','synthetic')
    with scope.connect_sqlite(path) as connection:
        connection.execute('CREATE TABLE example(value TEXT)')
        connection.execute('INSERT INTO example VALUES (?)',('synthetic',))
        assert connection.execute('PRAGMA journal_mode').fetchone()[0]=='delete'
        assert connection.execute('PRAGMA cache_spill').fetchone()[0]==0
        assert connection.execute('PRAGMA temp_store').fetchone()[0]==2
    with pytest.raises(sqlite3.ProgrammingError):connection.execute('SELECT 1')
    scope.atomic(scope.file('audit','after','.json'),{'synthetic':True})
    with scope.connect_sqlite(path) as reopened:
        assert reopened.execute('SELECT value FROM example').fetchone()==('synthetic',)
    assert scope.budget._reserved==0


def test_sqlite_setup_or_full_transaction_cannot_leave_a_quota_lock(scope,monkeypatch):
    path=scope.sqlite_file('memory','synthetic')
    monkeypatch.setattr(module,'MAX_NATIVE_BYTES',32768)
    with pytest.raises(CaptureUnavailable):scope.connect_sqlite(path)
    assert scope.budget._reserved==0
    monkeypatch.setattr(module,'MAX_NATIVE_BYTES',262144)
    with pytest.raises(sqlite3.DatabaseError):
        with scope.connect_sqlite(path) as connection:
            connection.execute('CREATE TABLE example(value BLOB)')
            connection.execute('INSERT INTO example VALUES (zeroblob(262144))')
    assert scope.budget._reserved==0
    assert scope.budget.usage()[0]<=module.MAX_NATIVE_BYTES
    scope.atomic(scope.file('audit','after','.json'),{'synthetic':True})


def test_legacy_durable_functions_keep_their_existing_behavior_without_capture(tmp_path):
    from core.durable import atomic_write_text,fsync_append
    path=tmp_path/'outside'/'plain.txt'
    atomic_write_text(path,'first');fsync_append(path,'second')
    assert path.read_text()=='firstsecond\n'


def test_separate_processes_cannot_double_spend_shared_namespace(scope):
    import subprocess
    import sys
    code = """from core.runtime.capture_budget import CaptureBudget
from core.runtime.capture import CaptureUnavailable
from pathlib import Path
import sys
root=Path(sys.argv[1])
budget=CaptureBudget(root,limit=lambda:100,file_limit=lambda:100)
sys.stdin.readline()
try:
    budget.write(root/sys.argv[2],b'x'*70,append=True)
except CaptureUnavailable:
    sys.exit(3)
"""
    peers=[subprocess.Popen([sys.executable,'-c',code,str(scope.root),f'{i}.jsonl'],
                            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
           for i in range(2)]
    for child in peers:
        child.stdin.write(b'go\n');child.stdin.flush()
    try:
        results=[child.communicate(timeout=10) for child in peers]
        assert sorted(child.returncode for child in peers)==[0,3],results
        assert scope.budget.usage()[0]==70
    finally:
        for child in peers:
            if child.poll() is None:child.kill();child.wait()


def test_sqlite_database_and_live_rollback_journal_fit_the_same_quota(scope,monkeypatch):
    path=scope.sqlite_file('memory','synthetic')
    monkeypatch.setattr(module,'MAX_NATIVE_BYTES',262144)
    with scope.connect_sqlite(path) as connection:
        connection.execute('CREATE TABLE example(value BLOB)')
        connection.execute('INSERT INTO example VALUES (zeroblob(20000))')
    with scope.connect_sqlite(path) as connection:
        connection.execute('UPDATE example SET value=zeroblob(24000)')
        assert path.with_name(path.name+'-journal').exists()
        assert scope.budget.usage()[0]<=module.MAX_NATIVE_BYTES
        with pytest.raises(CaptureUnavailable):
            scope.budget.write(scope.root/'competing.json',b'x'*200000)
    assert not path.with_name(path.name+'-journal').exists()
    assert scope.budget._reserved==0


def test_global_durable_writer_cannot_escape_active_namespace(scope,tmp_path):
    from core.durable import atomic_write_text,fsync_append
    path=tmp_path/'outside.txt'
    with pytest.raises(CaptureUnavailable):atomic_write_text(path,'synthetic')
    with pytest.raises(CaptureUnavailable):fsync_append(path,'synthetic')
    assert not path.exists()


def test_absolute_deadline_blocks_original_file_reads_projects_and_writes(tmp_path,monkeypatch):
    from datetime import datetime,timedelta,timezone
    from core.runtime.capture_scope import bind_capture
    import core.runtime.capture_budget as budget_module
    until=datetime.now(timezone.utc)+timedelta(seconds=30)
    with bind_capture(Port(),tmp_path/'deadline',expires_at=until.isoformat()) as current:
        path=current.file('audit','synthetic','.json');current.atomic(path,{'value':'synthetic'})
        before=path.read_bytes()
        monkeypatch.setattr(budget_module.time,'time',lambda:until.timestamp())
        for operation in [lambda:current.read(path),lambda:current.atomic(path,{'value':'later'}),
                          lambda:current.append(path,{'value':'later'}),
                          lambda:current.project('native.memory.note',{'body':'later'}),
                          lambda:current.directory('another')]:
            with pytest.raises(CaptureUnavailable):operation()
        assert path.read_bytes()==before and not (current.root/'another').exists()


@pytest.mark.parametrize('until',['','not a date','2026-01-01T00:00:00','2020-01-01T00:00:00+00:00'])
def test_invalid_or_expired_deadline_creates_no_native_namespace(tmp_path,until):
    from core.runtime.capture_scope import CaptureScope
    path=tmp_path/'invalid'
    with pytest.raises(CaptureUnavailable):CaptureScope(Port(),path,expires_at=until)
    assert not path.exists()


def test_retained_sqlite_handles_cannot_read_write_or_commit_past_deadline(tmp_path,monkeypatch):
    from datetime import datetime,timedelta,timezone
    import core.runtime.capture_budget as budget_module
    until=datetime.now(timezone.utc)+timedelta(seconds=30)
    with bind_capture(Port(),tmp_path/'deadline',expires_at=until.isoformat()) as current:
        path=current.sqlite_file('memory','synthetic')
        con=current.connect_sqlite(path)
        con.execute('CREATE TABLE example(value INTEGER)')
        con.execute('INSERT INTO example VALUES (1)');con.commit()
        cursor=con.execute('SELECT value FROM example')
        con.execute('INSERT INTO example VALUES (2)')
        monkeypatch.setattr(budget_module.time,'time',lambda:until.timestamp())
        for operation in [lambda:con.execute('INSERT INTO example VALUES (3)'),
                          lambda:cursor.execute('INSERT INTO example VALUES (4)'),
                          cursor.fetchone,con.commit]:
            with pytest.raises(CaptureUnavailable):operation()
        con.close()
        assert current.budget._reserved==0
        with sqlite3.connect(path) as check:
            assert check.execute('SELECT value FROM example').fetchall()==[(1,)]
