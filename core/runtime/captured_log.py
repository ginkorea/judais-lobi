"""Current-source-bound native append-only originals, shared by audit and cognition."""
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import re

from core.runtime.capture import CaptureUnavailable,MAX_RECORD_BYTES,decode,encode


def canonical(value):
    return json.dumps(decode(encode(value)),sort_keys=True,ensure_ascii=False,
        allow_nan=False,separators=(",",":")).encode("utf-8")


class CapturedLog:
    def __init__(self,scope,path,kind):
        self.scope,self.path,self.kind=scope,Path(path),kind
        self._live()
        try:
            parts=self.path.relative_to(scope.root).parts
            if (kind not in {"audit","cognition"} or not parts or len(parts)>16
                    or any(p in {".","..",""} for p in parts) or self.path.suffix!=".jsonl"):
                raise ValueError
            self.stream_id=hashlib.sha256(("native.log/1\0"+"/".join(parts)).encode("utf-8")).hexdigest()
        except Exception:raise CaptureUnavailable() from None

    def _live(self):
        from core.runtime.capture_scope import active_capture
        if active_capture() is not self.scope:raise CaptureUnavailable()
        self.scope.budget.require_live()

    def _head(self,create=False):
        self._live()
        try:
            result=decode(encode(self.scope.port.authorize("native.log",
                {"kind":self.kind,"stream_id":self.stream_id,"create":create})))
            if set(result)!={"allowed","head","expires_at"} or result["allowed"] is not True:raise ValueError
            head=result["head"]
            if (not isinstance(head,dict) or set(head)!={"seq","sha256","bytes"}
                    or type(head["seq"]) is not int or head["seq"]<0
                    or type(head["bytes"]) is not int or not 0<=head["bytes"]<=64*1024*1024
                    or not isinstance(head["sha256"],str)
                    or head["seq"]==0 and (not create or head!={"seq":0,"sha256":"","bytes":0})
                    or head["seq"]>0 and (head["bytes"]==0 or re.fullmatch("[0-9a-f]{64}",head["sha256"]) is None)):
                raise ValueError
            until=datetime.fromisoformat(result["expires_at"])
            if until.tzinfo is None or until.timestamp()<=datetime.now(timezone.utc).timestamp():raise ValueError
            old=self.scope.budget.deadline
            self.scope.budget.deadline=min(old,until.timestamp()) if old is not None else until.timestamp()
            self._live()
            return head
        except Exception:raise CaptureUnavailable() from None

    def append(self,record):
        self._live()
        with self.scope.budget.guard() as free:
            head=self._head(create=True)
            frame={"kind":self.kind,"stream_id":self.stream_id,"seq":head["seq"]+1,
                "previous_sha256":head["sha256"],"record":record}
            clean=self.scope.project("native.log",frame,
                preserve=("kind","stream_id","seq","previous_sha256"))
            raw=canonical(clean)
            if len(raw)>MAX_RECORD_BYTES or len(raw)+1>free:raise CaptureUnavailable()
            digest=hashlib.sha256(raw).hexdigest()
            try:
                seal=decode(encode(self.scope.port.seal("native.log",
                    {"kind":self.kind,"stream_id":self.stream_id,"sha256":digest})))
                if seal!={"sha256":digest}:raise ValueError
            except Exception:raise CaptureUnavailable() from None
            self._live()
            if head["bytes"]==0:self.scope.budget.write(self.path,b"",append=True)
            self.scope.budget.write(self.path,raw+b"\n",append=True,expected_size=head["bytes"])

    def records(self,tail=None):
        self._live()
        from core.runtime.capture_budget import read_private
        with self.scope.budget.guard():
            head=self._head()
            raw=read_private(self.scope.root,self.path,64*1024*1024,
                live=self._live,expected_size=head["bytes"])
            frames=[];previous=""
            for index,line in enumerate(raw.splitlines(keepends=True),1):
                if not line.endswith(b"\n"):raise CaptureUnavailable()
                value=line[:-1];frame=decode(value)
                if (set(frame)!={"kind","stream_id","seq","previous_sha256","record"}
                        or frame["kind"]!=self.kind or frame["stream_id"]!=self.stream_id
                        or type(frame["seq"]) is not int or frame["seq"]!=index
                        or frame["previous_sha256"]!=previous or not isinstance(frame["record"],dict)
                        or canonical(frame)!=value):raise CaptureUnavailable()
                previous=hashlib.sha256(value).hexdigest();frames.append(frame)
            if len(frames)!=head["seq"] or previous!=head["sha256"]:raise CaptureUnavailable()
            if tail is not None:frames=frames[-tail:] if tail else []
            rows=[]
            for frame in frames:
                if self._head()!=head:raise CaptureUnavailable()
                clean=self.scope.project("native.log.read",frame,
                    preserve=("kind","stream_id","seq","previous_sha256"))
                rows.append(clean["record"])
            return rows
